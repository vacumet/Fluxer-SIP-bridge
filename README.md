# fluxer-sip-bridge

Connects calls from Asterisk to a voice channel in Fluxer. The bridge registers as a SIP
extension. When someone calls it, a bot joins the voice channel, and it leaves when the
last call ends. Several people can call at once, and they hear both the channel and each
other.

The bot announces incoming calls in the text chat of the voice channel, and people in the
chat can make it call a number. It can also receive faxes as images and send images as faxes.

## Status

Incoming calls work against a real Fluxer instance. The automated tests run the telephony
side against Asterisk 20 (incoming and outgoing calls, two-way audio, several callers, PIN)
and the Fluxer side against a fake gateway and HTTP API. Fax is tested in both directions
against the fax machine in Asterisk, over T.38 and over plain audio, but not yet through a
telephone operator.

## Installation

You need your own Fluxer instance with LiveKit, an Asterisk PBX and a Linux server with
Docker.

    git clone https://github.com/vacumet/Fluxer-SIP-bridge.git
    cd Fluxer-SIP-bridge

1. **The bot.** Create it and add it to your community as described in
   [Adding the bot to a community](#adding-the-bot-to-a-community).
2. **Asterisk.** Add `asterisk/pjsip_fluxer.conf` and `asterisk/extensions_fluxer.conf` to
   your configuration, change the password and run:

       asterisk -rx "module reload res_pjsip.so"
       asterisk -rx "dialplan reload"

3. **Settings.** Run `cp .env.example .env` and fill it in.
4. **Start.** Run `docker compose up -d --build` (the first build compiles PJSIP).
5. **Check.** `docker compose logs -f` should show "Logged in to Fluxer" and
   "Registered with Asterisk". Then call 800.

## Adding the bot to a community

Fluxer calls a guild a community. You need the Manage Community permission (`MANAGE_GUILD`)
in it, or Administrator.

1. Open your user settings in Fluxer, go to **Applications** and choose
   **Create application**.
2. Open the application and copy the **Bot token** under **Secrets & tokens** to `FLUXER_BOT_TOKEN` in `.env`. Anyone
   with the token controls the bot, so keep it secret. If it leaks, regenerate it on the
   same page.
3. Under **OAuth2 URL builder**, select the `bot` scope and these bot permissions:

   | Permission | Used for |
   | --- | --- |
   | `VIEW_CHANNEL` | Seeing the voice channel and its chat |
   | `CONNECT` | Joining the voice channel |
   | `SPEAK` | Sending the callers' audio |
   | `SEND_MESSAGES` | Writing in the chat |
   | `ATTACH_FILES` | Posting received faxes |

4. Copy the **Authorize URL** and open it in your browser. It looks like this, where
   3181568 is the five permissions above:

       https://chat.example.com/oauth2/authorize?client_id=APPLICATION_ID&scope=bot&permissions=3181568

5. Pick your community and approve. The bot now shows up in the member list.
6. If the voice channel is private or has its own permissions, give the bot's role the same
   permissions in that channel.
7. Turn on **Developer mode** in your user settings (search for it there). Then right-click
   the community and choose **Copy community ID** for `FLUXER_GUILD_ID`, and right-click the
   voice channel and choose **Copy channel ID** for `FLUXER_CHANNEL_ID`.

Turn off **Public bot** on the application page if nobody else should be able to add the bot
to their community. Leave **Require OAuth2 code grant** off, because the bridge has no
redirect URI.

If the bot is already in the community but lacks a permission, change its role in the
community settings. You do not need to invite it again.

## Chat

The bot uses the text chat that belongs to the voice channel in `FLUXER_CHANNEL_ID`. It
ignores other channels and messages from other bots.

When someone calls in, it writes `Call from: 0701234567`. The number is what Asterisk sends
as caller ID. With a PIN set, the message comes when the call arrives, before the code has
been entered.

| Command | What it does |
| --- | --- |
| `!call 0701234567` | Joins the voice channel and calls the number. Spaces, hyphens, dots, slashes and parentheses are removed |
| `!fax 0812345678` | Sends the attached images as a fax, see [Fax](#fax) |
| `!calls` | Lists the current voice and fax calls with their ID, number and duration |
| `!hangup 0701234567` | Ends the call to or from that number |
| `!hangup #12` | Ends the call with that ID. The `#` can be left out, but a call with the number 12 then goes first |
| `!hangup` | Ends every call, and removes faxes that wait to be sent |
| `!history` | Shows the ten latest calls with time, duration and result. `!history 25` shows more, 25 at most |
| `!help` | Shows the commands |

If nobody answers within `DIAL_TIMEOUT` seconds the bot gives up. If a call cannot be
connected, it writes why.

`!calls` looks like this. The duration counts from the answer, and a call that is not answered
yet shows its state instead:

    Current calls
    #12 · voice · from 0701234567 · 3:25
    #13 · fax · to 0812345678 · waiting

Everyone who can read the chat can use `!calls`, `!history` and `!help`. The other commands
follow `DIAL_ROLES`.

The history holds the latest 200 calls, with their numbers, in the Docker volume `data`, so it
survives restarts and updates. Change the amount with `HISTORY_SIZE`, where 0 turns it off. To
erase it, run `docker compose down -v` and start again. Calls that are refused because of
`ALLOWED_CALLERS` or `MAX_CALLS` are not listed.

### Allowing outgoing calls

Asterisk decides which numbers the bridge can reach, and the supplied configuration allows
none. Add the ones you want to the `from-fluxer` context in `extensions.conf`.
`asterisk/extensions_fluxer.conf` has examples for internal extensions and for a trunk.

**Outgoing calls can cost money.** By default everyone who can write in the chat can use the
commands. Set `DIAL_ROLES` to the IDs of the roles that may (right-click a role in the
community settings and choose **Copy role ID**), and keep the patterns in `from-fluxer`
narrow so that premium and foreign numbers are out of reach.

## Fax

Fax uses a second extension in Asterisk, next to the one for voice. The bridge starts
[D-Modem](https://github.com/D-Modem/D-Modem), a software modem that is included in the
Docker image, and the modem registers that extension itself.

1. Add the `fluxerfax` sections of `asterisk/pjsip_fluxer.conf` and the 801 lines of
   `asterisk/extensions_fluxer.conf` to Asterisk, and reload.
2. Point the fax number of your trunk at `PJSIP/fluxerfax`. A number of its own is best,
   because the fax line answers every call as a fax machine.
3. Set `FAX_SIP_USER`, `FAX_SIP_PASSWORD` and `FAX_ID` in `.env` and restart the bridge.
   The log should show "Fax line registered with Asterisk".
4. Give the bot `ATTACH_FILES` in the channel.

A received fax is posted as `Fax from: 0812345678` with one image per page.

To send one, write `!fax 0812345678` and attach up to ten images to the same message. Each
image becomes one A4 page, in the order they are attached. The bot writes whether the fax was
delivered. The number has to be allowed in the `from-fluxer` context, and `DIAL_ROLES` applies
to `!fax` too.

Good to know:

- Fax is black and white at about 200 dpi. Text comes out well, photos are coarse.
- The line handles one fax at a time. Outgoing faxes wait in a queue, which is lost if the
  bridge restarts.
- Faxes are often private. Set `FAX_CHANNEL_ID` to post them in a channel that fewer people
  can read. The bot needs its permissions there, and `!fax` then works only there. Faxes then
  show in `!calls` and `!history` only in that channel, and can be hung up only there.
- `!hangup` also works in the middle of a fax. Pages that have already arrived are still posted,
  because the sender has been told that they were delivered.
- T.38 makes fax over IP much more reliable. It needs support in your trunk and
  `t38_udptl=yes` on its endpoint in Asterisk. Without it, faxes go as G.711 audio, which
  tends to work for short faxes and a good connection. If T.38 causes trouble, set
  `FAX_T38=no`.
- The fax line uses UDP or TCP for SIP, even when `SIP_TRANSPORT` is `tls`. It then expects
  Asterisk on port 5060.

## Network

| Traffic | Port |
| --- | --- |
| SIP from Asterisk to the bridge | UDP 5062 |
| Audio from Asterisk to the bridge | UDP 21000 and up, two ports per call |
| SIP from Asterisk to the fax line | UDP and TCP 5064 |
| Fax audio and T.38 from Asterisk to the fax line | A random UDP port for each call, in the range the system uses for outgoing connections (32768-60999 on most Linux systems) |
| From the bridge to Fluxer | The gateway and LiveKit, on the same addresses and ports as the clients use |

Do not open 5062 or 5064 to the internet. The bridge rejects calls from addresses other than
Asterisk and those in `SIP_ALLOWED_PEERS`.

## PIN

With `PIN` set, the bridge answers with a tone and waits for the code. Three short low
tones mean the code was wrong. After three attempts the call is hung up. The bot does not
join the channel until the code is correct.

## Troubleshooting

| Log | Cause |
| --- | --- |
| `Registration failed: 401` | Wrong `SIP_USER` or `SIP_PASSWORD` |
| `Rejecting call from unknown address` | Asterisk sends from another address: add it to `SIP_ALLOWED_PEERS` |
| `VOICE_PERMISSION_DENIED` | The bot lacks VIEW_CHANNEL or CONNECT |
| `Could not write in the chat: 403` | The bot lacks SEND_MESSAGES in the voice channel |
| `No connection to ...: Not Found` in the chat | The number is missing from the `from-fluxer` context |
| `Fax line: ... registration with ...: 401` | Wrong `FAX_SIP_USER` or `FAX_SIP_PASSWORD` |
| `Could not write in the chat: 403` for a fax only | The bot lacks ATTACH_FILES in the fax channel |
| Faxes break off half way | Packet loss or no T.38. Check that the trunk uses G.711 and try `FAX_T38=no` |
| `Fluxer did not answer` | Wrong ID, or the bot is not in the community |
| `the new Fluxer voice server` | The channel uses `fluxer_voice`, which refuses bots. Turn it off for the community |
| The bot is in the channel but everything is silent | The LiveKit UDP ports cannot be reached, or the bot lacks SPEAK |

`SIP_LOG_LEVEL=5` shows every SIP message.

## Tests

`python -m pytest tests` runs everything except the Asterisk tests. Those need a local
Asterisk on 127.0.0.1:5060 with the files in `asterisk/` (password `secret`) and
`tests/asterisk_test_extensions.conf`, and are enabled with `RUN_ASTERISK=1`. The fax tests
also need the password `secret2` for `fluxerfax` and the path of `dmodemd` in `FAX_MODEM`. See
the Dockerfile for how to build it.

## License

GNU General Public License version 2 or later (GPL-2.0-or-later), the same as PJSIP, which
the bridge builds on. The full text is in [LICENSE](LICENSE).

The Docker image also contains D-Modem's `dmodemd`, which is a separate program under the GNU
Affero General Public License version 3. It is built from unmodified source, and the
Dockerfile names the exact version.
