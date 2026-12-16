from __future__ import annotations

import asyncio
import logging
from collections import OrderedDict, abc, deque
from contextlib import suppress
from datetime import UTC, datetime, timedelta
from functools import partial
from time import time
from typing import TYPE_CHECKING, Any, Literal

import aiohttp

from src.api import GQLClient, HTTPClient
from src.auth import _AuthState
from src.config import (
    CHANNEL_REFETCH_BACKOFF,
    CHANNEL_REFETCH_MAX_ATTEMPTS,
    MAX_CHANNELS,
    ClientType,
    State,
    WebsocketTopic,
)
from src.exceptions import (
    ExitRequest,
    RequestException,
    TwitchUnavailableError,
)
from src.i18n import _
from src.library_sync import LibrarySyncService
from src.models.campaign import DropsCampaign
from src.models.channel import Channel
from src.notifications import NotificationService
from src.services.channel_service import ChannelService
from src.services.claimed_drops import ClaimedDropsStore
from src.services.inventory_service import InventoryService
from src.services.maintenance import MaintenanceService
from src.services.message_handlers import MessageHandlerService
from src.services.stream_selector import StreamSelector
from src.services.watch_service import WatchService
from src.utils import (
    AwaitableValue,
    ExponentialBackoff,
)
from src.websocket import WebsocketPool


if TYPE_CHECKING:
    from src.config import ClientInfo, GQLRequest, JsonType
    from src.config.settings import Settings
    from src.models.channel import Stream
    from src.models.drop import TimedDrop
    from src.models.game import Game
    from src.web.gui_manager import WebGUIManager


logger = logging.getLogger("TwitchDrops")
gql_logger = logging.getLogger("TwitchDrops.gql")

# Outer pause after a GQL call has already used its per-request retry budget.
# Caps at 10 minutes; reset after any state step that completes.
TWITCH_OUTAGE_BACKOFF_BASE = 2
TWITCH_OUTAGE_BACKOFF_MAX = 10 * 60
_TWITCH_UNAVAILABLE_TEMPLATE = "Twitch API unavailable, retrying in {seconds}s"


def _twitch_unavailable_message(seconds: int) -> str:
    """Status line for a GQL outage. English is the schema; other files fall back."""
    template = _TWITCH_UNAVAILABLE_TEMPLATE
    try:
        candidate = _.t["gui"]["status"]["twitch_unavailable"]
    except (KeyError, TypeError):
        candidate = ""
    if isinstance(candidate, str) and candidate.strip():
        template = candidate
    try:
        return template.format(seconds=seconds)
    except (KeyError, IndexError, ValueError):
        return _TWITCH_UNAVAILABLE_TEMPLATE.format(seconds=seconds)


class Twitch:
    def __init__(self, settings: Settings):
        self.settings: Settings = settings
        # State management
        self._state: State = State.IDLE
        self._state_change = asyncio.Event()
        self.wanted_games: list[Game] = []
        # auto-detected games from library sync (recently played first),
        # ranked below the user's games_to_watch in the effective watch list
        self.auto_watch_games: list[str] = []
        self.inventory: list[DropsCampaign] = []
        self._drops: dict[str, TimedDrop] = {}
        # persisted record of badge/emote drops verified as completed, so they stay
        # claimed across inventory reloads/restarts instead of being re-mined every time
        self.claimed_drops: ClaimedDropsStore = ClaimedDropsStore()
        # account-wide owned chat badge titles (incl. earned drop badges), refreshed each
        # inventory fetch - lets us detect already-earned BADGE drops (which are absent from
        # the inventory's gameEventDrops ledger) even on a fresh install / different machine
        self.owned_badge_titles: set[str] = set()
        self._campaigns: dict[str, DropsCampaign] = {}
        self._mnt_triggers: deque[datetime] = deque()
        # Client type and auth
        self._client_type: ClientInfo = ClientType.ANDROID_APP
        self._auth_state: _AuthState = _AuthState(self)
        # GUI (will be set by main.py)
        self.gui: WebGUIManager = None  # type: ignore[assignment]
        # API clients (will be initialized after GUI is set)
        self._http_client: HTTPClient | None = None
        self._gql_client: GQLClient | None = None
        # Storing and watching channels
        self.channels: OrderedDict[int, Channel] = OrderedDict()
        self.watching_channel: AwaitableValue[Channel] = AwaitableValue()
        self._watching_task: asyncio.Task[None] | None = None
        self._watching_restart = asyncio.Event()
        # how many times in a row CHANNEL_SWITCH has re-fetched the channel list
        # after finding nothing watchable; reset once we start watching again
        self._channel_refetch_attempts: int = 0
        # grows while Twitch GQL is unreachable; reset after a successful state step
        self._twitch_outage_backoff = ExponentialBackoff(
            base=TWITCH_OUTAGE_BACKOFF_BASE,
            maximum=TWITCH_OUTAGE_BACKOFF_MAX,
            variance=0.2,
        )
        # when True, CHANNELS_CLEANUP tears down every tracked channel (not just
        # the offline/unwanted ones); set by GAMES_UPDATE and by a CHANNEL_SWITCH
        # re-fetch, consumed and reset by CHANNELS_CLEANUP
        self._full_cleanup: bool = False
        # Manual mode tracking
        self._manual_target_channel: Channel | None = None
        self._manual_target_game: Game | None = None
        # Websocket
        self.websocket = WebsocketPool(self)
        # Maintenance task
        self._mnt_task: asyncio.Task[None] | None = None
        # Services
        self._maintenance_service: MaintenanceService = MaintenanceService(self)
        self._channel_service: ChannelService = ChannelService(self)
        self._message_handler_service: MessageHandlerService = MessageHandlerService(self)
        self._inventory_service: InventoryService = InventoryService(self)
        self._watch_service: WatchService = WatchService(self)
        self._stream_selector: StreamSelector = StreamSelector()
        self.library_sync: LibrarySyncService = LibrarySyncService(settings)
        self.notification_service: NotificationService = NotificationService(settings)
        self.notification_service.set_progress_provider(self.digest_progress_snapshot)
        # wall-clock moment mining last had nothing to watch; cleared when a channel starts
        self._mining_stalled_since: datetime | None = None

    def _ensure_api_clients(self) -> None:
        """Ensure API clients are initialized (called after GUI is set)."""
        if self._http_client is None:
            self._http_client = HTTPClient(self.settings, self.gui, self, self._client_type)
        if self._gql_client is None:
            self._gql_client = GQLClient(self._http_client, self._auth_state, self._client_type)

    async def get_session(self):
        """
        Get the HTTP session (for backward compatibility).

        Delegates to HTTPClient.
        """
        self._ensure_api_clients()
        assert self._http_client is not None
        return await self._http_client.get_session()

    def request(self, method: str, url: str | Any, **kwargs):
        """
        Make an HTTP request (for backward compatibility).

        Delegates to HTTPClient.
        """
        self._ensure_api_clients()
        assert self._http_client is not None
        return self._http_client.request(method, url, **kwargs)

    async def shutdown(self) -> None:
        start_time = time()
        await self.notification_service.stop()
        self.stop_watching()
        if self._watching_task is not None:
            self._watching_task.cancel()
            self._watching_task = None
        if self._mnt_task is not None:
            self._mnt_task.cancel()
            self._mnt_task = None
        # stop websocket and close HTTP session
        await self.websocket.stop(clear_topics=True)
        if self._http_client is not None:
            await self._http_client.close()
        self._drops.clear()
        self.channels.clear()
        self.inventory.clear()
        self._auth_state.clear()
        self.wanted_games.clear()
        self.auto_watch_games.clear()
        self._mnt_triggers.clear()
        # wait out the remainder of half a second (never negative) so aiohttp can
        # finish tearing the session down safely
        await asyncio.sleep(max(0.0, start_time + 0.5 - time()))

    def wait_until_login(self) -> abc.Coroutine[Any, Any, Literal[True]]:
        """Wait until the user is logged in."""
        return self._auth_state._logged_in.wait()

    def change_state(self, state: State) -> None:
        """Change the current state of the miner."""
        if self._state is not State.EXIT:
            # prevent state changing once we switch to exit state
            self._state = state
        self._state_change.set()

    def get_change_state_callable(self, state: State) -> abc.Callable[[], None]:
        """Return a callable that changes state when invoked (deferred call for GUI usage)."""
        return partial(self.change_state, state)

    def _plan_channel_refetch(self) -> tuple[bool, float]:
        """
        Decide what to do when CHANNEL_SWITCH finds no watchable channel.

        Rather than stalling in IDLE the moment the tracked channel list dries
        up (e.g. every channel we knew about drifted offline over a long watch
        session), we first re-fetch the directory a bounded number of times to
        re-discover live channels for every wanted game. The priority-ordered
        selection then naturally falls through to the next queue entry
        (auto -> idle) that actually has an online channel.

        Returns a ``(should_refetch, backoff_seconds)`` tuple. While attempts
        remain, this increments the attempt counter and returns
        ``(True, <backoff>)``; once exhausted it resets the counter and returns
        ``(False, 0.0)`` so the caller falls back to IDLE.
        """
        if self._channel_refetch_attempts < CHANNEL_REFETCH_MAX_ATTEMPTS:
            backoff = CHANNEL_REFETCH_BACKOFF[
                min(self._channel_refetch_attempts, len(CHANNEL_REFETCH_BACKOFF) - 1)
            ]
            self._channel_refetch_attempts += 1
            return True, float(backoff)
        self._channel_refetch_attempts = 0
        return False, 0.0

    def close(self) -> None:
        """
        Called when the application is requested to close by the user,
        usually by the console or application window being closed.
        """
        self.change_state(State.EXIT)

    def print(self, message: str) -> None:
        """Print a message in the GUI."""
        self.gui.print(message)

    def _remove_channel_topics(self, channels: abc.Iterable[Channel]) -> None:
        """Remove websocket topics for a list of channels."""
        topics_to_remove: list[str] = []
        for channel in channels:
            topics_to_remove.append(WebsocketTopic.as_str("Channel", "StreamState", channel.id))
            topics_to_remove.append(WebsocketTopic.as_str("Channel", "StreamUpdate", channel.id))
        if topics_to_remove:
            self.websocket.remove_topics(topics_to_remove)

    async def run(self) -> None:
        """Main entry point for the miner - handles exit requests."""
        while True:
            try:
                await self._run()
                break
            except ExitRequest:
                break
            except aiohttp.ContentTypeError as exc:
                raise RequestException(_.t["login"]["unexpected_content"]) from exc

    async def _run(self) -> None:
        """
        Main method that runs the whole client.

        Here, we manage several things, specifically:
        • Fetching the drops inventory to make sure that everything we can claim, is claimed
        • Selecting a stream to watch, and watching it
        • Changing the stream that's being watched if necessary
        """
        await self._run_setup()
        self.change_state(State.INVENTORY_FETCH)
        while True:
            try:
                if self._state is State.IDLE:
                    self.gui.status.update(_.t["gui"]["status"]["idle"])
                    self.stop_watching()
                    # clear the flag and wait until it's set again
                    self._state_change.clear()
                elif self._state is State.INVENTORY_FETCH:
                    await self._state_inventory_fetch()
                elif self._state is State.GAMES_UPDATE:
                    await self._state_games_update()
                elif self._state is State.CHANNELS_CLEANUP:
                    await self._state_channels_cleanup()
                elif self._state is State.CHANNELS_FETCH:
                    await self._state_channels_fetch()
                elif self._state is State.CHANNEL_SWITCH:
                    await self._state_channel_switch()
                elif self._state is State.EXIT:
                    self.gui.status.update(_.t["gui"]["status"]["exiting"])
                    # we've been requested to exit the application
                    break
            except TwitchUnavailableError as exc:
                # Stay in the current state and try the same step again. Do not
                # log out or drop cookies: Twitch is down, the session is not.
                await self._wait_out_twitch_outage(exc)
                continue
            else:
                self._twitch_outage_backoff.reset()
            await self._state_change.wait()

    async def _wait_out_twitch_outage(self, exc: TwitchUnavailableError) -> None:
        """Log, show status, and sleep with backoff until Twitch answers or we exit."""
        delay = next(self._twitch_outage_backoff)
        seconds = max(1, round(delay))
        message = _twitch_unavailable_message(seconds)
        logger.warning("%s (%s)", message, exc)
        self.gui.status.update(message)
        self.print(message)
        # The state-change event is usually still set from the transition that
        # entered this step. Clear it, then sleep out the backoff. A websocket
        # handler can schedule INVENTORY_FETCH while Twitch is down; that must
        # not shorten this wait. Only EXIT does.
        self._state_change.clear()
        loop = asyncio.get_running_loop()
        deadline = loop.time() + delay
        # First sleep is the full backoff so logs and tests see that delay.
        # A non-exit wake only waits out whatever time is left.
        sleep_for = delay
        while self._state is not State.EXIT:
            if sleep_for <= 0:
                return
            sleep_task = asyncio.create_task(asyncio.sleep(sleep_for))
            wake_task = asyncio.create_task(self._state_change.wait())
            done, pending = await asyncio.wait(
                {sleep_task, wake_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            for task in pending:
                with suppress(asyncio.CancelledError):
                    await task
            if sleep_task in done and not sleep_task.cancelled():
                return
            self._state_change.clear()
            sleep_for = deadline - loop.time()

    async def _run_setup(self) -> None:
        """Initialise API clients, websocket, the watch loop and default topics."""
        # Initialize API clients now that GUI is available
        self._ensure_api_clients()
        auth_state = await self.get_auth()
        await self.websocket.start()
        # NOTE: watch task is explicitly restarted on each new run
        if self._watching_task is not None:
            self._watching_task.cancel()
        self._watching_task = asyncio.create_task(self._watch_service.watch_loop())
        # Add default topics
        self.websocket.add_topics(
            [
                WebsocketTopic(
                    "User", "Drops", auth_state.user_id, self._message_handler_service.process_drops
                ),
                WebsocketTopic(
                    "User",
                    "Notifications",
                    auth_state.user_id,
                    self._message_handler_service.process_notifications,
                ),
            ]
        )
        self._full_cleanup = False
        # digest scheduling is its own task: MaintenanceService is recreated on
        # every inventory fetch and must not own a timer that has to survive that
        self.notification_service.start()

    async def _state_inventory_fetch(self) -> None:
        # ensure the websocket is running
        await self.websocket.start()
        await self.fetch_inventory()
        self.gui.set_games({campaign.game for campaign in self.inventory})
        # Broadcast unwanted items (based on settings)
        self.gui.broadcast_wanted_items()
        # Save state on every inventory fetch
        self.change_state(State.GAMES_UPDATE)

    async def _state_games_update(self) -> None:
        # claim drops from expired and active campaigns. Pass the source so a
        # websocket claim that completes during this loop keeps its channel.
        logger.info("Checking for claimable drops")
        logger.debug("Campaigns in inventory: %s", self.inventory)
        for campaign in self.inventory:
            if not campaign.upcoming:
                for drop in campaign.drops:
                    if drop.can_claim:
                        await drop.claim(source="inventory")
        # sync external game libraries and refresh the auto watch list
        await self.sync_game_libraries()
        # figure out which games we want based on the two-tier watch list
        # (user's games_to_watch first, then library-detected games)
        self.wanted_games.clear()
        games_to_watch: list[str] = self.get_effective_watch_list()
        next_hour: datetime = datetime.now(UTC) + timedelta(hours=1)
        logger.info("effective watch list: %s", games_to_watch)
        logger.info(
            "inventory has %d eligible campaigns",
            sum(1 for c in self.inventory if c.eligible),
        )
        logger.debug("inventories: %s", self.inventory)

        # Log detailed game -> campaigns -> channels mapping
        if logger.isEnabledFor(logging.DEBUG):
            self._output_campaign_mapping(next_hour)

        logger.info("Building wanted games list")
        # Build wanted_games list preserving the two-tier watch list order.
        # StreamSelector appends every other campaigned game (idle_behavior)
        # at the lowest priority, behind the manual/auto tiers.
        self.wanted_games = self._stream_selector.get_wanted_games(
            self.settings, self.inventory, self.settings.games_to_watch, self.auto_watch_games
        )
        logger.info("Wanted games list built")

        # notify about campaigns that weren't around for watched games last cycle
        await self.notification_service.track_new_campaigns(self.inventory, games_to_watch)

        if self.wanted_games:
            logger.info("Wanted games: %s", ", ".join(game.name for game in self.wanted_games))
        else:
            logger.warning(
                "No wanted games found! games_to_watch=%s, eligible_campaigns=%d",
                games_to_watch,
                sum(1 for c in self.inventory if c.eligible and c.can_earn_within(next_hour)),
            )

        # Handle manual mode: check if manual game still has drops
        if self.is_manual_mode():
            manual_has_drops = any(
                campaign.can_earn_within(next_hour)
                and campaign.game == self._manual_target_game
                for campaign in self.inventory
            )
            if not manual_has_drops:
                self.exit_manual_mode("All drops completed for manual game")
            elif self._manual_target_game in self.wanted_games:
                # Move manual game to front of wanted_games for priority
                self.wanted_games.remove(self._manual_target_game)
                self.wanted_games.insert(0, self._manual_target_game)
                logger.info(f"Manual mode: prioritizing game {self._manual_target_game.name}")

        # the auto watch list may have changed - push the fresh tree
        self.gui.broadcast_wanted_items()

        self._full_cleanup = True
        self.restart_watching()
        self.change_state(State.CHANNELS_CLEANUP)

    async def _state_channels_cleanup(self) -> None:
        self.gui.status.update(_.t["gui"]["status"]["cleanup"])
        channels = self.channels
        if not self.wanted_games or self._full_cleanup:
            # no games selected or we're doing full cleanup: remove everything
            to_remove_channels: list[Channel] = list(channels.values())
        else:
            # remove all channels that:
            to_remove_channels = [
                channel
                for channel in channels.values()
                if (
                    not channel.acl_based  # aren't ACL-based
                    and (
                        channel.offline  # and are offline
                        # or online but aren't streaming the game we want anymore
                        or (channel.game is None or channel.game not in self.wanted_games)
                    )
                )
            ]
        self._full_cleanup = False
        if to_remove_channels:
            self._remove_channel_topics(to_remove_channels)
            for channel in to_remove_channels:
                del channels[channel.id]
                # Don't remove from GUI - batch_update in CHANNELS_FETCH will handle it atomically
        if self.wanted_games:
            self.change_state(State.CHANNELS_FETCH)
        else:
            # with no games available, we switch to IDLE after cleanup
            self.print(_.t["status"]["no_campaign"])
            self._note_mining_stalled()
            await self.notification_service.notify_mining_stalled(_.t["status"]["no_campaign"])
            self.change_state(State.IDLE)

    async def _state_channels_fetch(self) -> None:
        self.gui.status.update(_.t["gui"]["status"]["gathering"])
        channels = self.channels
        # start with all current channels, keep them in memory for smooth update
        new_channels: set[Channel] = set(channels.values())
        channels.clear()
        # gather and add ACL channels from campaigns
        # NOTE: we consider only campaigns that can be progressed
        # NOTE: we use another set so that we can set them online separately
        no_acl: set[Game] = set()
        acl_channels: set[Channel] = set()
        next_hour = datetime.now(UTC) + timedelta(hours=1)
        for campaign in self.inventory:
            if campaign.game in self.wanted_games and campaign.can_earn_within(next_hour):
                if campaign.allowed_channels:
                    acl_channels.update(campaign.allowed_channels)
                else:
                    no_acl.add(campaign.game)
        # remove all ACL channels that already exist from the other set
        acl_channels.difference_update(new_channels)
        # use the other set to set them online if possible
        await self.bulk_check_online(acl_channels)
        # finally, add them as new channels
        new_channels.update(acl_channels)
        for game in no_acl:
            # for every campaign without an ACL, for it's game,
            # add a list of live channels with drops enabled
            new_channels.update(await self.get_live_streams(game, drops_enabled=True))
        # sort them descending by viewers, by priority and by game priority
        # NOTE: Viewers sort also ensures ONLINE channels are sorted to the top
        # NOTE: We can drop using the set now, because there's no more channels being added
        ordered_channels: list[Channel] = sorted(
            new_channels, key=ChannelService.get_viewers_key, reverse=True
        )
        ordered_channels.sort(key=lambda ch: ch.acl_based, reverse=True)
        ordered_channels.sort(key=self._channel_service.get_priority)
        # ensure that we won't end up with more channels than we can handle
        # NOTE: we trim from the end because that's where the non-priority,
        # offline (or online but low viewers) channels end up
        to_remove_channels = ordered_channels[MAX_CHANNELS:]
        ordered_channels = ordered_channels[:MAX_CHANNELS]
        if to_remove_channels:
            # tracked channels and gui were cleared earlier, so no need to do it here
            # just make sure to unsubscribe from their topics
            self._remove_channel_topics(to_remove_channels)
        # set our new channel list and update GUI in one batch
        for channel in ordered_channels:
            channels[channel.id] = channel
        # Batch update GUI - prevents flickering from individual adds
        self.gui.channels.batch_update(ordered_channels)
        # subscribe to these channel's state updates
        to_add_topics: list[WebsocketTopic] = []
        for channel_id in channels:
            to_add_topics.append(
                WebsocketTopic(
                    "Channel",
                    "StreamState",
                    channel_id,
                    self._message_handler_service.process_stream_state,
                )
            )
            to_add_topics.append(
                WebsocketTopic(
                    "Channel",
                    "StreamUpdate",
                    channel_id,
                    self._message_handler_service.process_stream_update,
                )
            )
        self.websocket.add_topics(to_add_topics)
        # relink watching channel after cleanup
        # NOTE: this replaces 'self.watching_channel's internal value with the new object
        # Don't call stop_watching() here - let CHANNEL_SWITCH handle it to avoid clearing drop display
        watching_channel = self.watching_channel.get_with_default(None)
        if watching_channel is not None:
            new_watching: Channel | None = channels.get(watching_channel.id)
            if new_watching is not None and self.can_watch(new_watching):
                self.watch(new_watching, update_status=False)
            # If channel not found, CHANNEL_SWITCH will handle selecting a new one
        # pre-display the active drop with a substracted minute
        for channel in channels.values():
            # check if there's any channels we can watch first
            if self.can_watch(channel):
                if (active_campaign := self.get_active_campaign(channel)) is not None and (
                    active_drop := active_campaign.first_drop
                ) is not None:
                    active_drop.display(countdown=False, subone=True)
                break
        self.change_state(State.CHANNEL_SWITCH)

    async def _state_channel_switch(self) -> None:
        self.gui.status.update(_.t["gui"]["status"]["switching"])
        channels = self.channels

        # Determine the best channel to watch
        new_watching: Channel | None = None
        selected_channel: Channel | None = self.gui.channels.get_selection()
        watching_channel: Channel | None = self.watching_channel.get_with_default(None)

        # Handle user selection
        if selected_channel is not None and self.can_watch(selected_channel):
            # Check if this is a game change -> enter manual mode
            if watching_channel and selected_channel.game != watching_channel.game:
                self.enter_manual_mode(selected_channel)
            new_watching = selected_channel
        # Handle manual mode
        elif self.is_manual_mode():
            # Try to stay on manual target channel
            if self._manual_target_channel and self.can_watch(self._manual_target_channel):
                new_watching = self._manual_target_channel
            else:
                # Manual channel offline, find another channel for same game
                for channel in channels.values():
                    if channel.game == self._manual_target_game and self.can_watch(channel):
                        new_watching = channel
                        self._manual_target_channel = channel
                        game_name = (
                            self._manual_target_game.name
                            if self._manual_target_game
                            else "Unknown"
                        )
                        logger.info(
                            f"Manual mode: switching to {channel.name} (same game: {game_name})"
                        )
                        break
                # No channels available for manual game -> exit manual mode
                if new_watching is None:
                    self.exit_manual_mode("No channels available for manual game")
        # Auto-select best channel based on priority
        else:
            for channel in sorted(channels.values(), key=self._channel_service.get_priority):
                if self.can_watch(channel) and self.should_switch(channel):
                    new_watching = channel
                    break

        if new_watching is not None:
            # Switch to new channel
            self._channel_refetch_attempts = 0
            self.watch(new_watching)
            # Display the active drop for the new channel
            if (active_campaign := self.get_active_campaign(new_watching)) is not None and (
                active_drop := active_campaign.first_drop
            ) is not None:
                active_drop.display(countdown=False, subone=True)
            self._state_change.clear()
        elif watching_channel is not None and self.can_watch(watching_channel):
            # Continue watching current channel
            self._channel_refetch_attempts = 0
            if self.is_manual_mode() and self._manual_target_game:
                status_text = f"🎯 Manual Mode: Watching {watching_channel.name} for {self._manual_target_game.name}"
            else:
                status_text = _.t["status"]["watching"].format(channel=watching_channel.name)
            self.gui.status.update(status_text)
            self._state_change.clear()
        else:
            # Nothing among the currently-tracked channels is watchable. Before
            # stalling in IDLE, re-fetch the directory a bounded number of times
            # so we re-discover live channels for the wanted games and fall
            # through to the next queue entry (auto -> idle) that has one online.
            should_refetch, backoff = self._plan_channel_refetch()
            if should_refetch:
                logger.info(
                    "No watchable channel among tracked channels; re-fetching the "
                    "channel list (attempt %d/%d, after %ds)",
                    self._channel_refetch_attempts,
                    CHANNEL_REFETCH_MAX_ATTEMPTS,
                    int(backoff),
                )
                self.gui.status.update(_.t["gui"]["status"]["gathering"])
                if backoff:
                    await asyncio.sleep(backoff)
                # Only force the re-fetch if nothing else changed state during the
                # backoff (e.g. a maintenance reload or drop claim) - otherwise let
                # that queued transition take precedence.
                if self._state is State.CHANNEL_SWITCH:
                    # full re-fetch: drop every tracked channel and rebuild from
                    # the directory (CHANNELS_CLEANUP honours _full_cleanup)
                    self._full_cleanup = True
                    self.change_state(State.CHANNELS_CLEANUP)
            else:
                # Re-fetching kept coming up empty: genuinely nothing online across
                # the whole queue right now. Fall back to IDLE; the periodic
                # maintenance reload will resume mining.
                self.print(_.t["status"]["no_channel"])
                self._note_mining_stalled()
                await self.notification_service.notify_mining_stalled(_.t["status"]["no_channel"])
                self.change_state(State.IDLE)

    def can_watch(self, channel: Channel) -> bool:
        """Delegate to WatchService."""
        return self._watch_service.can_watch(channel)

    def should_switch(self, channel: Channel) -> bool:
        """Delegate to WatchService."""
        return self._watch_service.should_switch(channel)

    def watch(self, channel: Channel, *, update_status: bool = True) -> None:
        """Delegate to WatchService."""
        self._mining_stalled_since = None
        self._watch_service.watch(channel, update_status=update_status)

    def _note_mining_stalled(self) -> None:
        """Remember the first moment of the current stall for the digest progress line."""
        if self._mining_stalled_since is None:
            self._mining_stalled_since = datetime.now(UTC)

    def digest_progress_snapshot(self) -> dict[str, Any]:
        """
        Point-in-time mining picture folded into a digest when it is sent.

        One row per active campaign's current drop. The drop being watched is
        marked so the renderer can list it first.
        """
        watching = self.watching_channel.get_with_default(None)
        channel_name = getattr(watching, "name", None) if watching is not None else None
        game = getattr(watching, "game", None) if watching is not None else None
        game_name = getattr(game, "name", None) if game is not None else None
        campaigns: list[dict[str, Any]] = []
        for campaign in self.inventory:
            if not getattr(campaign, "active", False):
                continue
            drop = campaign.first_drop
            if drop is None:
                continue
            images: list[str | None] = []
            for benefit in getattr(drop, "benefits", []) or []:
                raw_image = getattr(benefit, "image_url", None)
                text = str(raw_image).strip() if raw_image else ""
                images.append(text or None)
            box_art = getattr(campaign.game, "box_art_url", None)
            campaigns.append(
                {
                    "game": campaign.game.name,
                    "campaign": campaign.name,
                    "drop": drop.name,
                    "percent": int(drop.progress * 100),
                    "remaining_minutes": max(0, int(drop.remaining_minutes)),
                    "mining_now": bool(game_name) and campaign.game.name == game_name,
                    "game_id": getattr(campaign.game, "id", None),
                    "game_box_art": str(box_art).strip() if box_art else None,
                    "benefit_images": images,
                }
            )
        if channel_name and game_name:
            state = "watching"
        elif self._mining_stalled_since is not None:
            state = "stalled"
        else:
            state = "idle"
        stalled = self._mining_stalled_since
        return {
            "state": state,
            "channel": channel_name,
            "game": game_name,
            "game_id": getattr(game, "id", None) if game is not None else None,
            "stalled_since": stalled.isoformat() if stalled is not None else None,
            "campaigns": campaigns,
        }

    def stop_watching(self) -> None:
        """Delegate to WatchService."""
        self._watch_service.stop_watching()

    def restart_watching(self) -> None:
        """Delegate to WatchService."""
        self._watch_service.restart_watching()

    def is_manual_mode(self) -> bool:
        """Check if manual mode is currently active."""
        return self._manual_target_channel is not None and self._manual_target_game is not None

    @property
    def manual_target_game(self) -> Game | None:
        """The game pinned by manual mode, if any (read-only view for services)."""
        return self._manual_target_game

    def enter_manual_mode(self, channel: Channel) -> None:
        """
        Enter manual mode for the given channel's game.

        Args:
            channel: The channel that was manually selected by the user
        """
        if channel.game is None:
            logger.warning("Cannot enter manual mode: channel %s has no game", channel.name)
            return

        self._manual_target_channel = channel
        self._manual_target_game = channel.game
        logger.info(f"Entered manual mode for game: {channel.game.name}, channel: {channel.name}")

        # Broadcast manual mode change to GUI
        self.gui.broadcast_manual_mode_change(self.get_manual_mode_info())

    def exit_manual_mode(self, reason: str = "") -> None:
        """
        Exit manual mode and return to automatic channel selection.

        Args:
            reason: Optional reason for exiting manual mode (for logging)
        """
        if not self.is_manual_mode():
            return

        game_name = self._manual_target_game.name if self._manual_target_game else "Unknown"
        logger.info(
            f"Exiting manual mode for game: {game_name}. Reason: {reason or 'User requested'}"
        )

        self._manual_target_channel = None
        self._manual_target_game = None

        # Broadcast manual mode change to GUI
        self.gui.broadcast_manual_mode_change(self.get_manual_mode_info())

        # Trigger channel switch to select new channel automatically
        self.change_state(State.CHANNEL_SWITCH)

    def get_manual_mode_info(self) -> dict[str, Any]:
        """
        Get current manual mode status information.

        Returns:
            Dictionary with manual mode status including active state and game name
        """
        if self.is_manual_mode():
            return {
                "active": True,
                "game_name": self._manual_target_game.name if self._manual_target_game else "",
                "channel_name": self._manual_target_channel.name
                if self._manual_target_channel
                else "",
            }
        return {"active": False}

    def on_channel_update(
        self, channel: Channel, stream_before: Stream | None, stream_after: Stream | None
    ) -> None:
        """Delegate to MessageHandlerService."""
        self._message_handler_service.on_channel_update(channel, stream_before, stream_after)

    async def get_auth(self) -> _AuthState:
        """Get authentication state (validates token if needed)."""
        await self._auth_state.validate()
        return self._auth_state

    async def gql_request(
        self, ops: GQLRequest | abc.Sequence[GQLRequest]
    ) -> JsonType | list[JsonType]:
        """
        Execute GraphQL request(s).

        Delegates to GQLClient for execution.
        """
        self._ensure_api_clients()
        assert self._gql_client is not None
        return await self._gql_client.request(ops)

    async def fetch_campaigns(
        self, campaigns_chunk: list[tuple[str, JsonType]]
    ) -> dict[str, JsonType]:
        """Delegate to InventoryService."""
        return await self._inventory_service.fetch_campaigns(campaigns_chunk)

    async def fetch_inventory(self) -> None:
        """Delegate to InventoryService."""
        await self._inventory_service.fetch_inventory()

    def get_active_campaign(self, channel: Channel | None = None) -> DropsCampaign | None:
        """Delegate to InventoryService."""
        return self._inventory_service.get_active_campaign(channel)

    # --- Inventory state ownership -------------------------------------------------
    # These methods let InventoryService drive an inventory refresh without reaching
    # into the client's private state directly - the client stays the sole owner of
    # its drop/campaign/maintenance bookkeeping.

    def reset_inventory_state(self) -> None:
        """Clear the per-fetch inventory bookkeeping before it's repopulated."""
        self._drops.clear()
        self.gui.inv.clear()
        self.inventory.clear()
        self._mnt_triggers.clear()

    def register_campaign(self, campaign: DropsCampaign) -> None:
        """Track a freshly-fetched campaign (and its drops) in the inventory."""
        self._drops.update({drop.id: drop for drop in campaign.drops})
        self.inventory.append(campaign)
        self._campaigns[campaign.id] = campaign

    def set_maintenance_triggers(self, triggers: abc.Iterable[datetime]) -> None:
        """Replace the maintenance trigger schedule, dropping any already in the past."""
        self._mnt_triggers.extend(sorted(triggers))
        now = datetime.now(UTC)
        while self._mnt_triggers and self._mnt_triggers[0] <= now:
            self._mnt_triggers.popleft()

    def next_maintenance_trigger(self, upper_bound: datetime) -> datetime:
        """
        Pop and return the earliest queued maintenance trigger at or before
        ``upper_bound``, or ``upper_bound`` itself when none is queued that early.
        """
        next_trigger = upper_bound
        while self._mnt_triggers and self._mnt_triggers[0] <= next_trigger:
            next_trigger = self._mnt_triggers.popleft()
        return next_trigger

    def get_drop(self, drop_id: str) -> TimedDrop | None:
        """Look up a currently-tracked drop by its ID."""
        return self._drops.get(drop_id)

    def restart_maintenance_task(self) -> None:
        """(Re)start the background maintenance task after an inventory refresh."""
        if self._mnt_task is not None and not self._mnt_task.done():
            self._mnt_task.cancel()
        self._mnt_task = asyncio.create_task(self._maintenance_service.run_maintenance_task())

    def is_exiting(self) -> bool:
        """Whether the miner has been asked to exit (checked during long fetches)."""
        return self._state is State.EXIT

    async def sync_game_libraries(self, *, force: bool = False) -> list[str]:
        """
        Sync external game libraries (Steam, ...) and refresh the auto watch
        list: owned games with active campaigns, ranked recently-played
        (within 12 months) first, then by soonest campaign deadline. The auto
        list ranks below the user's games_to_watch and never modifies it
        (see get_effective_watch_list).

        Failures are logged but never interrupt the mining loop.

        Returns:
            The list of game names that are new on the auto watch list.
        """
        if not self.library_sync.enabled:
            if self.auto_watch_games:
                self.auto_watch_games = []
                self.gui.broadcast_auto_watch(self.auto_watch_games)
            return []
        try:
            await self.library_sync.sync(force=force)
            auto_games = self.library_sync.get_auto_watch_games(
                (campaign.game.name, campaign.ends_at) for campaign in self.inventory
            )
        except Exception:
            logger.exception("Library sync failed")
            return []
        user_games = {name.casefold() for name in self.settings.games_to_watch}
        previous = {name.casefold() for name in self.auto_watch_games}
        added = [
            name
            for name in auto_games
            if name.casefold() not in previous and name.casefold() not in user_games
        ]
        if auto_games != self.auto_watch_games:
            self.auto_watch_games = auto_games
            self.gui.broadcast_auto_watch(auto_games)
        if added:
            self.print(
                _.t["status"]
                .get("library_sync_added", "Library sync: added {games} to Games to Watch")
                .format(games=", ".join(added))
            )
        return added

    def get_effective_watch_list(self) -> list[str]:
        """
        The two-tier watch list: user-selected games (in priority order)
        followed by auto-detected library games (recently played first).

        This does not include the idle_behavior.mine_all_when_idle tier:
        that's appended by StreamSelector (see get_wanted_games /
        get_wanted_game_tree) at the lowest priority, behind every game on
        this list.
        """
        return LibrarySyncService.combine_watch_lists(
            self.settings.games_to_watch, self.auto_watch_games
        )

    async def get_live_streams(
        self, game: Game, *, limit: int = 20, drops_enabled: bool = True
    ) -> list[Channel]:
        """Delegate to ChannelService."""
        return await self._channel_service.get_live_streams(
            game, limit=limit, drops_enabled=drops_enabled
        )

    async def bulk_check_online(self, channels: abc.Iterable[Channel]):
        """Delegate to ChannelService."""
        await self._channel_service.bulk_check_online(channels)

    def _filter_wanted_campaigns(self, next_hour: datetime) -> list[Game]:
        """
        Filter campaigns to find wanted games based on settings and benefits.
        """
        wanted_games: list[Game] = []
        games_to_watch: list[str] = self.settings.games_to_watch
        mining_benefits: dict[str, bool] = self.settings.mining_benefits

        for game_name in games_to_watch:
            game_name_lower: str = game_name.lower()
            for campaign in self.inventory:
                game: Game = campaign.game
                if (
                    game.name.lower() == game_name_lower
                    and game not in wanted_games
                    and campaign.can_earn_within(next_hour)
                    and campaign.has_wanted_unclaimed_benefits(mining_benefits)
                ):
                    wanted_games.append(game)
                    break
        return wanted_games

    def _output_campaign_mapping(self, next_hour: datetime) -> None:
        logger.info("=== Active Campaigns Mapping ===")
        from collections import defaultdict

        game_campaign_map: dict[str, list[tuple[DropsCampaign, list[str]]]] = defaultdict(list)
        for campaign in self.inventory:
            if campaign.eligible and not campaign.finished:
                logger.info("eligible Campaign: %s - %s", campaign.name, campaign.game.name)
            if campaign.can_earn_within(next_hour):
                channel_names = []
                if campaign.allowed_channels:
                    channel_names = [ch.name for ch in campaign.allowed_channels]
                else:
                    channel_names = ["<directory>"]
                game_campaign_map[campaign.game.name].append((campaign, channel_names))
        for game_name in sorted(game_campaign_map.keys()):
            logger.debug(f"Game: {game_name}")
            for campaign, channel_list in game_campaign_map[game_name]:
                status_info = f"{'ACTIVE' if campaign.active else 'UPCOMING'}"
                ends_info = campaign.ends_at.astimezone().strftime("%Y-%m-%d %H:%M")
                channel_info = (
                    f"{len(channel_list)} channels"
                    if channel_list[0] != "<directory>"
                    else "directory"
                )
                logger.debug(f"  └─ Campaign: {campaign.name} [{status_info}] (ends: {ends_info})")
                logger.debug(f"     Channels: {channel_info}")
                if channel_list[0] != "<directory>" and len(channel_list) <= 10:
                    logger.debug(f"     └─ {', '.join(channel_list)}")
                elif channel_list[0] != "<directory>":
                    logger.debug(
                        f"     └─ {', '.join(channel_list[:10])} ... (+{len(channel_list) - 10} more)"
                    )
        logger.info("=== End Campaigns Mapping ===")
