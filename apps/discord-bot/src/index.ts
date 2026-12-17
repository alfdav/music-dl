/**
 * Bot entrypoint. Wires config → client → voice → playback → commands,
 * registers the slash commands for the allowed guild, and dispatches
 * interactions to the handler.
 */

import {
  Client,
  Events,
  GatewayIntentBits,
  REST,
  Routes,
  type ChatInputCommandInteraction,
} from "discord.js";

import { parseConfig } from "./config";
import { MusicDlClient } from "./musicDlClient";
import { QueueState } from "./queue";
import { VoiceManager, Playback } from "./player";
import { buildCommands, handleInteraction } from "./commands";
import {
  handleControllerInteraction,
  postOrUpdateControllerPanel,
  type PostPanelOptions,
} from "./controller";

async function main(): Promise<void> {
  const config = parseConfig();

  const client = new Client({
    intents: [
      GatewayIntentBits.Guilds,
      GatewayIntentBits.GuildVoiceStates,
      GatewayIntentBits.GuildMessages,
    ],
  });

  const musicDl = new MusicDlClient(config.musicDlBaseUrl, config.musicDlBotToken);
  const queue = new QueueState();
  const voice = new VoiceManager();
  const playback = new Playback(voice, queue, musicDl);

  const logger = {
    error: (...args: unknown[]) => console.error("[bot]", ...args),
  };
  const deps = {
    config,
    client: musicDl,
    queue,
    voice,
    playback,
    logger,
    controller: {
      postOrUpdate: async (options?: PostPanelOptions) => {
        await postOrUpdateControllerPanel(client, deps, options);
      },
    },
  };

  // Register slash commands for the allowed guild only.
  const rest = new REST({ version: "10" }).setToken(config.discordToken);
  const commands = buildCommands().map((c) => c.toJSON());
  await rest.put(
    Routes.applicationGuildCommands(
      config.discordApplicationId,
      config.allowedGuildId,
    ),
    { body: commands },
  );
  console.log(`Registered ${commands.length} slash commands.`);

  client.on(Events.InteractionCreate, async (interaction) => {
    if (await handleControllerInteraction(interaction, deps)) return;
    if (!interaction.isChatInputCommand()) return;
    await handleInteraction(interaction as ChatInputCommandInteraction, deps);
  });

  client.once(Events.ClientReady, (c) => {
    console.log(`Logged in as ${c.user.tag}.`);
    void postOrUpdateControllerPanel(client, deps).catch((error) => {
      logger.error("failed to post DJAI remote:", (error as Error).message);
    });
  });

  await client.login(config.discordToken);
}

// Log instead of crashing on stray async failures (e.g. Discord 10062).
process.on("unhandledRejection", (reason) => console.error("[bot] unhandledRejection:", reason));
process.on("uncaughtException", (error) => console.error("[bot] uncaughtException:", error));

main().catch((err) => {
  console.error("Fatal:", err);
  process.exit(1);
});
