/**
 * Slash command registration + dispatch (R4).
 *
 * Exactly 13 commands are defined. Each handler runs ensureAuthorized
 * before doing any work, and /play never triggers a download.
 */

import {
  MessageFlags,
  SlashCommandBuilder,
  type ChatInputCommandInteraction,
  type GuildMember,
  type SlashCommandSubcommandBuilder,
} from "discord.js";

import type { BotConfig } from "./config";
import type { PostPanelOptions } from "./controller";
import type { MusicDlClient, ResolveResult, ResolvedItem } from "./musicDlClient";
import { MusicDlError } from "./musicDlClient";
import type { QueueState, RepeatMode } from "./queue";
import type { VoiceManager, Playback } from "./player";
import { ensureAuthorized } from "./auth";
import { classifyError, ErrorKind, userMessage } from "./errors";
import { runPicker } from "./picker";

export interface CommandDeps {
  config: BotConfig;
  client: MusicDlClient;
  queue: QueueState;
  voice: VoiceManager;
  playback: Playback;
  logger?: { error: (...args: unknown[]) => void };
  // Optional override for the picker so tests can substitute a mock
  // without building a full Discord button-collector runtime.
  picker?: typeof runPicker;
  controller?: { postOrUpdate: (options?: PostPanelOptions) => Promise<void> };
}

const REPEAT_CHOICES: ReadonlyArray<{ name: string; value: RepeatMode }> = [
  { name: "off", value: "off" },
  { name: "one", value: "one" },
  { name: "all", value: "all" },
];

const QUERY_OPTION = {
  name: "query",
  description: "URL, playlist name, or search text",
} as const;

const PLAYLIST_NAME_OPTION = {
  name: "name",
  description: "Playlist name or ID",
} as const;

type CommandOptionKind = "query" | "volume" | "repeat";

type PlaylistSubcommandSpec = {
  name: "list" | "switch" | "add";
  description: string;
  option?: typeof PLAYLIST_NAME_OPTION;
};

type CommandSpec = {
  name: string;
  description: string;
  option?: CommandOptionKind;
  subcommands?: readonly PlaylistSubcommandSpec[];
};

const COMMAND_SPECS = [
  { name: "djai", description: "Show or refresh the DJAI remote controls" },
  { name: "summon", description: "Join your current voice channel" },
  { name: "leave", description: "Disconnect and clear playback state" },
  { name: "play", description: "Resolve and queue a track, playlist, or search result", option: "query" },
  {
    name: "playlist",
    description: "List, switch to, or add a saved playlist",
    subcommands: [
      { name: "list", description: "Show saved playlists" },
      { name: "switch", description: "Replace the queue with a saved playlist", option: PLAYLIST_NAME_OPTION },
      { name: "add", description: "Append a saved playlist to the queue", option: PLAYLIST_NAME_OPTION },
    ],
  },
  { name: "pause", description: "Pause the current track" },
  { name: "resume", description: "Resume paused playback" },
  { name: "skip", description: "Skip to the next queued item" },
  { name: "queue", description: "Show the current queue" },
  { name: "nowplaying", description: "Show what is currently playing" },
  { name: "volume", description: "Set playback volume (0 – 200%)", option: "volume" },
  { name: "repeat", description: "Set repeat mode", option: "repeat" },
  { name: "download", description: "Resolve and explicitly download", option: "query" },
] as const satisfies readonly CommandSpec[];

function addQueryOption(builder: SlashCommandBuilder): void {
  builder.addStringOption((o) =>
    o.setName(QUERY_OPTION.name).setDescription(QUERY_OPTION.description).setRequired(true),
  );
}

function addPlaylistNameOption(
  builder: SlashCommandSubcommandBuilder,
): void {
  builder.addStringOption((o) =>
    o.setName(PLAYLIST_NAME_OPTION.name).setDescription(PLAYLIST_NAME_OPTION.description).setRequired(true),
  );
}

function buildCommand(spec: CommandSpec): SlashCommandBuilder {
  const builder = new SlashCommandBuilder().setName(spec.name).setDescription(spec.description);

  if (spec.option === "query") {
    addQueryOption(builder);
  } else if (spec.option === "volume") {
    builder.addIntegerOption((o) =>
      o
        .setName("level")
        .setDescription("Volume level (0 – 200)")
        .setMinValue(0)
        .setMaxValue(200)
        .setRequired(true),
    );
  } else if (spec.option === "repeat") {
    builder.addStringOption((o) =>
      o
        .setName("mode")
        .setDescription("off | one | all")
        .setRequired(true)
        .addChoices(...REPEAT_CHOICES),
    );
  }

  for (const sub of spec.subcommands ?? []) {
    builder.addSubcommand((s) => {
      s.setName(sub.name).setDescription(sub.description);
      if (sub.option) addPlaylistNameOption(s);
      return s;
    });
  }

  return builder;
}

/** Definitions for exactly 13 slash commands (R4-AC13). */
export function buildCommands() {
  return COMMAND_SPECS.map(buildCommand);
}

/** Names of all commands this bot registers. Exported for test inspection. */
export const COMMAND_NAMES = COMMAND_SPECS.map((spec) => spec.name);

/**
 * Dispatcher. Called from the interactionCreate handler.
 * Every command enforces the authorization gate before doing anything.
 */
export async function handleInteraction(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  // R4-AC12: auth gate before every command.
  const authz = ensureAuthorized(interaction, deps.config);
  if (!authz.ok) {
    await safeReply(interaction, { content: authz.message, ephemeral: true });
    return;
  }

  const name = interaction.commandName;
  try {
    switch (name) {
      case "summon":
        return await handleSummon(interaction, deps);
      case "djai":
        return await handleDjai(interaction, deps);
      case "leave":
        return await handleLeave(interaction, deps);
      case "play":
        return await handlePlay(interaction, deps);
      case "playlist":
        return await handlePlaylist(interaction, deps);
      case "pause":
        return await handlePause(interaction, deps);
      case "resume":
        return await handleResume(interaction, deps);
      case "skip":
        return await handleSkip(interaction, deps);
      case "queue":
        return await handleQueue(interaction, deps);
      case "nowplaying":
        return await handleNowPlaying(interaction, deps);
      case "volume":
        return await handleVolume(interaction, deps);
      case "repeat":
        return await handleRepeat(interaction, deps);
      case "download":
        return await handleDownload(interaction, deps);
      default:
        await safeReply(interaction, {
          content: `Unknown command: ${name}`,
          ephemeral: true,
        });
    }
  } catch (error) {
    deps.logger?.error(`command '${name}' failed:`, (error as Error).message);
    await safeReply(interaction, {
      content: userMessage(classifyError(error)),
      ephemeral: true,
    });
  }
}

// ---------------------------------------------------------------------------
// Individual command handlers
// ---------------------------------------------------------------------------

async function handleDjai(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  await interaction.deferReply({ flags: MessageFlags.Ephemeral });
  if (deps.controller) {
    await deps.controller.postOrUpdate({ forceNew: true });
  }
  await safeReply(interaction, { content: "DJAI remote is active in this channel." });
}

async function handleSummon(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  const member = interaction.member as GuildMember | null;
  const voiceChannel = member?.voice?.channel ?? null;
  if (!voiceChannel) {
    await safeReply(interaction, {
      content: "Join a voice channel first, then call /summon.",
      ephemeral: true,
    });
    return;
  }
  const textChannel = interaction.channel;
  if (!textChannel) {
    await safeReply(interaction, {
      content: "I can only join when called from a text channel.",
      ephemeral: true,
    });
    return;
  }
  // Voice join can take several seconds (UDP handshake + entersState wait),
  // which exceeds Discord's 3s interaction-ack budget. Defer first.
  await interaction.deferReply();
  try {
    await deps.voice.join(voiceChannel, textChannel);
    await safeEdit(interaction, `Joined **${voiceChannel.name}**.`);
  } catch (error) {
    // Full object so we see stack + cause (voice errors nest their root cause)
    deps.logger?.error("summon failed:", error);
    await safeEdit(interaction, userMessage(ErrorKind.VoiceConnectionFailed));
  }
}

async function handleLeave(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  deps.playback.stop();
  // Pass guildId so VoiceManager can also tear down any ghost voice
  // session Discord may still be holding from a previous process.
  deps.voice.leave(interaction.guildId ?? undefined);
  await safeReply(interaction, { content: "Left the voice channel." });
}

async function handlePlay(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  const query = interaction.options.getString("query", true).trim();
  if (!query) {
    await safeReply(interaction, {
      content: "Query cannot be empty.",
      ephemeral: true,
    });
    return;
  }

  // Resolution can take a moment; acknowledge the interaction.
  await interaction.deferReply();

  let result: ResolveResult;
  try {
    result = await deps.client.resolve(query);
  } catch (error) {
    // Backend/auth/parse failures are backend problems — don't tell the
    // user their track was not found when the backend never answered.
    await safeEdit(interaction, userMessage(classifyError(error)));
    return;
  }

  if (result.kind === "choices") {
    const choices = result.choices.slice(0, 5);
    if (choices.length === 0) {
      await safeEdit(interaction, "No results found.");
      return;
    }
    if (choices.length === 1) {
      // R8-AC4: single result queues directly without selection.
      await queueAndMaybeStart(interaction, deps, choices, "Queued");
      return;
    }
    // R8-AC1/AC2/AC3: present up to 5 visible choices, wait for the user
    // to pick one, queue the selection. Timeout leaves the queue untouched.
    const picker = deps.picker ?? runPicker;
    const result2 = await picker(interaction, choices);
    if (!result2) return;
    // Button click is acknowledged inside runPicker before it edits the
    // reply, so no follow-up deferUpdate is needed here.
    await queueAndMaybeStart(interaction, deps, [result2.choice], "Queued");
    return;
  }

  // R4-AC3: direct track/playlist queue immediately; NEVER downloads.
  const items = result.items;
  if (items.length === 0) {
    await safeEdit(interaction, "No playable items in that resolution.");
    return;
  }
  const label = result.kind === "playlist" ? "Queued playlist" : "Queued";
  await queueAndMaybeStart(interaction, deps, items, label);
}

async function handlePlaylist(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  const action = interaction.options.getSubcommand(true);
  await interaction.deferReply({ flags: MessageFlags.Ephemeral });

  if (action === "list") {
    const playlists = await deps.client.playlists();
    if (playlists.length === 0) {
      await safeEdit(interaction, "No Tidal playlists found.");
      return;
    }
    const lines = playlists
      .slice(0, 25)
      .map((playlist, index) => `${index + 1}. ${playlist.name} (${playlist.num_tracks} tracks)`);
    await safeEdit(interaction, lines.join("\n").slice(0, 1900));
    return;
  }

  const query = interaction.options.getString("name", true).trim();
  if (!query) {
    await safeEdit(interaction, "Playlist name cannot be empty.");
    return;
  }

  const playlist = await findSavedPlaylist(deps, query);
  if (!playlist) {
    await safeEdit(interaction, `No saved playlist found for "${query}".`);
    return;
  }

  const items = await deps.client.playlistItems(playlist.id);
  if (items.length === 0) {
    await safeEdit(interaction, "No playable items in that playlist.");
    return;
  }

  deps.queue.setRepeat("all");
  if (action === "switch") {
    deps.queue.clear();
    deps.queue.append(items as unknown as Parameters<typeof deps.queue.append>[0]);
    await deps.playback.playCurrent();
    await safeEdit(interaction, `Switched to **${playlist.name}** in repeat mode: ${items.length} tracks.`);
    return;
  }

  if (action === "add") {
    await appendAndMaybeStart(deps, items);
    await safeEdit(interaction, `Added **${playlist.name}** to queue: ${items.length} tracks.`);
    return;
  }

  await safeEdit(interaction, `Unknown playlist action: ${action}`);
}

async function handlePause(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  const paused = deps.playback.pause();
  await safeReply(interaction, {
    content: paused ? "Paused." : "Nothing is currently playing.",
  });
}

async function handleResume(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  const resumed = deps.playback.resume();
  await safeReply(interaction, {
    content: resumed ? "Resumed." : "Nothing to resume.",
  });
}

async function handleSkip(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  // skip() fetches the next playable URL from the backend; can exceed 3s.
  await interaction.deferReply();
  const next = await deps.playback.skip();
  if (!next) {
    await safeEdit(interaction, "Queue is empty.");
    return;
  }
  await safeEdit(
    interaction,
    `Skipped → now playing **${next.title ?? next.id}**.`,
  );
}

async function handleQueue(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  const contents = deps.queue.contents();
  const currentPos = deps.queue.currentIndex();
  if (contents.length === 0) {
    await safeReply(interaction, { content: "Queue is empty." });
    return;
  }
  // Marker is tied to position, not id — duplicates in the queue must not
  // all render as ▶. (Codex-F-T2-003)
  const lines = contents.map((item, i) => {
    const mark = i === currentPos ? "▶" : " ";
    const title = (item as { title?: string }).title ?? item.id;
    const artist = (item as { artist?: string }).artist ?? "";
    return `${mark} ${i + 1}. ${title}${artist ? ` — ${artist}` : ""}`;
  });
  // Discord content cap is 2000 chars; trim conservatively.
  const body = lines.join("\n").slice(0, 1900);
  await safeReply(interaction, { content: "```\n" + body + "\n```" });
}

async function handleNowPlaying(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  const item = deps.queue.current() as
    | (ResolvedItem & { [k: string]: unknown })
    | null;
  if (!item) {
    await safeReply(interaction, { content: "Nothing playing." });
    return;
  }
  const title = item.title ?? String(item.id);
  const artist = item.artist ?? "Unknown artist";
  const duration = formatDuration(
    typeof item.duration === "number" ? item.duration : undefined,
  );
  await safeReply(interaction, {
    content: `**${title}** — ${artist}${duration ? ` · ${duration}` : ""}`,
  });
}

async function handleVolume(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  const level = interaction.options.getInteger("level", true);
  // 0–200 percent maps to 0.0–2.0 gain.
  const applied = deps.playback.setVolume(level / 100);
  await safeReply(interaction, {
    content: `Volume set to ${Math.round(applied * 100)}%.`,
  });
}

async function handleRepeat(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  const mode = interaction.options.getString("mode", true) as RepeatMode;
  deps.queue.setRepeat(mode);
  await safeReply(interaction, { content: `Repeat mode: **${mode}**.` });
}

async function handleDownload(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
): Promise<void> {
  const query = interaction.options.getString("query", true).trim();
  if (!query) {
    await safeReply(interaction, {
      content: "Query cannot be empty.",
      ephemeral: true,
    });
    return;
  }
  await interaction.deferReply();

  let result: ResolveResult;
  try {
    result = await deps.client.resolve(query);
  } catch (error) {
    // Backend/auth/parse failures are backend problems — don't tell the
    // user their track was not found when the backend never answered.
    await safeEdit(interaction, userMessage(classifyError(error)));
    return;
  }

  // Do not silently pick choices[0] or items[0] when the
  // resolve result is ambiguous or multi-item — the user would get a
  // download they didn't ask for. Require disambiguation for free-text
  // with multiple matches; iterate every track for a playlist.
  let targets: ResolvedItem[];
  if (result.kind === "choices") {
    if (result.choices.length === 0) {
      await safeEdit(interaction, "No downloadable items found.");
      return;
    }
    if (result.choices.length > 1) {
      const body = formatChoices(result.choices.slice(0, 5));
      await safeEdit(
        interaction,
        `Multiple matches — narrow the query or paste a direct URL:\n${body}`,
      );
      return;
    }
    targets = [result.choices[0]];
  } else {
    if (result.items.length === 0) {
      await safeEdit(interaction, "No downloadable items found.");
      return;
    }
    targets = [...result.items];
  }

  const jobs: Array<{ title: string; jobId: string }> = [];
  let firstTriggerError: unknown = null;
  for (const item of targets) {
    try {
      const job = await deps.client.triggerDownload(item.id);
      jobs.push({ title: item.title, jobId: job.job_id });
    } catch (error) {
      deps.logger?.error(
        `download trigger failed for ${item.id}:`,
        (error as Error).message,
      );
      if (firstTriggerError === null) firstTriggerError = error;
    }
  }

  if (jobs.length === 0) {
    // Codex-F-T2-005: surface the real error class instead of hard-coding
    // BackendUnavailable. Auth failures and backend 4xx/5xx were being
    // routed to the wrong message.
    await safeEdit(
      interaction,
      firstTriggerError
        ? userMessage(classifyError(firstTriggerError))
        : userMessage(ErrorKind.Unknown),
    );
    return;
  }

  if (jobs.length === 1) {
    await safeEdit(
      interaction,
      `Download queued for **${jobs[0].title}** (job \`${jobs[0].jobId}\`).`,
    );
    void pollDownload(interaction, deps, jobs[0].jobId, jobs[0].title);
    return;
  }

  // Codex-F-T2-004: multi-item downloads share the single interaction reply,
  // so parallel polls racing to editReply would overwrite each other's status.
  // Poll all jobs and render one aggregated summary per tick.
  void pollBatch(interaction, deps, jobs);
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

async function queueAndMaybeStart(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
  items: ResolvedItem[],
  label: string,
): Promise<void> {
  const wasEmpty = deps.queue.length === 0;
  const insertedAt = deps.queue.length;
  deps.queue.append(items as unknown as Parameters<typeof deps.queue.append>[0]);

  // R4-AC3: never triggers a download on /play.
  if (wasEmpty) {
    try {
      await deps.playback.playCurrent();
    } catch (error) {
      // Codex-F-T2-001: if initial playback fails, roll back the append
      // so a later /play can re-trigger playCurrent. Otherwise the failed
      // item wedges the queue and playback stays silent forever.
      deps.logger?.error("play start failed:", (error as Error).message);
      for (let i = deps.queue.length - 1; i >= insertedAt; i--) {
        deps.queue.removeAt(i);
      }
      await safeEdit(interaction, userMessage(classifyError(error)));
      return;
    }
  }

  const headline = items.length === 1
    ? `${label}: **${items[0].title}** — ${items[0].artist}`
    : `${label}: ${items.length} items`;
  await safeEdit(interaction, headline);
}

async function appendAndMaybeStart(
  deps: CommandDeps,
  items: ResolvedItem[],
): Promise<void> {
  const wasEmpty = deps.queue.length === 0;
  deps.queue.append(items as unknown as Parameters<typeof deps.queue.append>[0]);
  if (wasEmpty) await deps.playback.playCurrent();
}

async function findSavedPlaylist(
  deps: CommandDeps,
  query: string,
) {
  const playlists = await deps.client.playlists();
  const normalized = query.toLowerCase();
  return playlists.find((playlist) => playlist.id === query)
    ?? playlists.find((playlist) => playlist.name.toLowerCase() === normalized)
    ?? playlists.find((playlist) => playlist.name.toLowerCase().includes(normalized))
    ?? null;
}

function formatChoices(choices: ResolvedItem[]): string {
  return choices
    .map(
      (c, i) =>
        `${i + 1}. **${c.title}** — ${c.artist}${c.local ? " _(local)_" : ""}`,
    )
    .join("\n");
}

function formatDuration(seconds: number | undefined): string {
  if (!seconds || !Number.isFinite(seconds) || seconds <= 0) return "";
  const total = Math.floor(seconds);
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${s.toString().padStart(2, "0")}`;
}

const TERMINAL_STATUSES = new Set(["completed", "failed"]);
const POLL_INTERVAL_MS = 2_000;
const POLL_MAX_TICKS = 150; // ~5 minutes

async function pollDownload(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
  jobId: string,
  itemTitle: string,
): Promise<void> {
  for (let i = 0; i < POLL_MAX_TICKS; i++) {
    await new Promise((r) => setTimeout(r, POLL_INTERVAL_MS));
    try {
      const status = await deps.client.downloadStatus(jobId);
      if (TERMINAL_STATUSES.has(status.status)) {
        const summary =
          status.status === "completed"
            ? `Download of **${itemTitle}** completed.`
            : `Download of **${itemTitle}** failed.`;
        await safeEdit(interaction, summary);
        return;
      }
    } catch (error) {
      deps.logger?.error("poll error:", (error as Error).message);
      // Transient transport errors keep polling; permanent ones must not
      // leave the channel stuck on the last status forever.
      if (isTransientPollError(error)) continue;
      await safeEdit(
        interaction,
        `Lost track of the download of **${itemTitle}** (status polling failed).`,
      );
      return;
    }
  }
  await safeEdit(interaction, `Download of **${itemTitle}** is still in progress (stopped polling).`);
}

/**
 * Poll a batch of download jobs and render a single aggregated status
 * message as state changes. Prevents concurrent editReply races
 * (Codex-F-T2-004) by funneling every render through the same reply.
 *
 * Each job has its own independent poll loop (Codex-F-T2-009) so a slow
 * or hung status request can't stall updates for the rest of the batch.
 */
async function pollBatch(
  interaction: ChatInputCommandInteraction,
  deps: CommandDeps,
  jobs: ReadonlyArray<{ title: string; jobId: string }>,
): Promise<void> {
  const statuses: string[] = jobs.map(() => "queued");

  const renderSummary = () => {
    const completed = statuses.filter((s) => s === "completed").length;
    const failed = statuses.filter((s) => s === "failed").length;
    const pending = statuses.length - completed - failed;
    const lines = jobs.map(
      (j, idx) => `• ${statuses[idx]}: ${j.title}`,
    );
    return (
      `Batch download (${jobs.length} tracks): ` +
      `${completed} done, ${failed} failed, ${pending} in flight\n` +
      lines.join("\n").slice(0, 1800)
    );
  };

  // F-T2-010: serialize edits so an older summary can't overwrite a newer
  // one when two jobs transition in quick succession. We also coalesce a
  // burst into a single render: if another change arrives while an edit
  // is already queued, we just flip the `dirty` flag and the in-flight
  // chain picks up the latest state.
  let chain: Promise<void> = Promise.resolve();
  let dirty = false;
  let running = false;
  const scheduleRender = () => {
    dirty = true;
    if (running) return;
    running = true;
    chain = chain.then(async () => {
      while (dirty) {
        dirty = false;
        await safeEdit(interaction, renderSummary());
      }
      running = false;
    });
  };

  await safeEdit(interaction, renderSummary());

  const perJobResults = await Promise.allSettled(
    jobs.map((job, slot) =>
      pollSingleJob(deps, job, slot, statuses, scheduleRender),
    ),
  );

  // Wait for any pending coalesced render to flush before the final edit.
  await chain;

  // F-T2-011: restore the "(stopped polling)" suffix for jobs that never
  // reached a terminal state within POLL_MAX_TICKS, so the user knows
  // updates are frozen.
  const timedOut = perJobResults.some(
    (r, i) =>
      r.status === "fulfilled" && !TERMINAL_STATUSES.has(statuses[i]),
  );
  const finalMessage = timedOut
    ? renderSummary() + "\n(stopped polling)"
    : renderSummary();
  await safeEdit(interaction, finalMessage);
}

/**
 * Independent per-job poll loop. Updates `statuses[slot]` in place and
 * invokes `onChange` whenever the slot's value changes.
 *
 * F-T2-006/F-T2-008: distinguishes transient transport errors (kept
 * non-terminal, retried next tick) from permanent backend/auth/parse
 * errors (marked as terminal 'failed' so the user sees the failure).
 */
async function pollSingleJob(
  deps: CommandDeps,
  job: { title: string; jobId: string },
  slot: number,
  statuses: string[],
  onChange: () => void,
): Promise<void> {
  for (let tick = 0; tick < POLL_MAX_TICKS; tick++) {
    await new Promise((r) => setTimeout(r, POLL_INTERVAL_MS));
    if (TERMINAL_STATUSES.has(statuses[slot])) return;

    try {
      const s = await deps.client.downloadStatus(job.jobId);
      if (s.status !== statuses[slot]) {
        statuses[slot] = s.status;
        onChange();
      }
      if (TERMINAL_STATUSES.has(s.status)) return;
    } catch (error) {
      deps.logger?.error(
        `poll failed for ${job.jobId}:`,
        (error as Error).message,
      );
      // F-T2-008: only transport errors retry; permanent errors become
      // terminal so the user isn't left staring at "in flight" forever.
      if (isTransientPollError(error)) continue;
      statuses[slot] = "failed";
      onChange();
      return;
    }
  }
}

function isTransientPollError(error: unknown): boolean {
  if (error instanceof MusicDlError) {
    return error.code === "unreachable";
  }
  // Unknown error shapes default to transient — prefer retrying over
  // marking a running download as permanently failed on ambiguous signals.
  return true;
}

interface ReplyOptions {
  content: string;
  ephemeral?: boolean;
}

async function safeReply(
  interaction: ChatInputCommandInteraction,
  options: ReplyOptions,
): Promise<void> {
  try {
    if (interaction.deferred || interaction.replied) {
      // F-T3-002: clear components so stale picker buttons don't linger.
      await interaction.editReply({ content: options.content, components: [] });
    } else {
      // discord.js v14.16+ deprecated the `ephemeral: true` field in favor
      // of `flags: MessageFlags.Ephemeral`.
      await interaction.reply({
        content: options.content,
        flags: options.ephemeral ? MessageFlags.Ephemeral : undefined,
      });
    }
  } catch {
    // nothing more we can do — interaction likely expired.
  }
}

async function safeEdit(
  interaction: ChatInputCommandInteraction,
  content: string,
): Promise<void> {
  try {
    // F-T3-002: explicitly clear components. Discord preserves existing
    // components on partial edits, so without this the picker's disabled
    // buttons would linger on the final "Queued..." / error message.
    await interaction.editReply({ content, components: [] });
  } catch {
    // ignore
  }
}
