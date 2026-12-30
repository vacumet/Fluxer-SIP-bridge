# fluxer-sip-bridge

Connects calls from Asterisk to a voice channel in Fluxer. The bridge registers as a SIP
extension. When someone calls it, a bot joins the voice channel, and it leaves when the
last call ends. Several people can call at once, and they hear both the channel and each
other.

## Status

The telephony side is tested against Asterisk 20: registration, two-way audio, several
callers and PIN. The Fluxer gateway client is tested against a fake gateway. Audio in a
real LiveKit room, encrypted or not, and the Docker build have not been tested yet.

## Installation

You need your own Fluxer instance with LiveKit, an Asterisk PBX and a Linux server with
Docker.

    git clone https://github.com/vacumet/Fluxer-SIP-bridge.git
    cd Fluxer-SIP-bridge

1. **The bot.** Create a bot in Fluxer and invite it. It needs the VIEW_CHANNEL, CONNECT
   and SPEAK permissions in the voice channel.
2. **Asterisk.** Add `asterisk/pjsip_fluxer.conf` and `asterisk/extensions_fluxer.conf` to
   your configuration, change the password and run:

       asterisk -rx "module reload res_pjsip.so"
       asterisk -rx "dialplan reload"

3. **Settings.** Run `cp .env.example .env` and fill it in.
4. **Start.** Run `docker compose up -d --build` (the first build compiles PJSIP).
5. **Check.** `docker compose logs -f` should show "Logged in to Fluxer" and
   "Registered with Asterisk". Then call 800.

## Network

| Traffic | Port |
| --- | --- |
| SIP from Asterisk to the bridge | UDP 5062 |
| Audio from Asterisk to the bridge | UDP 21000 and up, two ports per call |
| From the bridge to Fluxer | The gateway and LiveKit, on the same addresses and ports as the clients use |

Do not open 5062 to the internet. The bridge rejects calls from addresses other than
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
| `Fluxer did not answer` | Wrong ID, or the bot is not in the community |
| `the new Fluxer voice server` | The channel uses `fluxer_voice`, which refuses bots. Turn it off for the community |
| The bot is in the channel but everything is silent | The LiveKit UDP ports cannot be reached, or the bot lacks SPEAK |

`SIP_LOG_LEVEL=5` shows every SIP message.

## Tests

`python -m pytest tests` runs everything except the Asterisk tests. Those need a local
Asterisk on 127.0.0.1:5060 with the files in `asterisk/` (password `secret`) and
`tests/asterisk_test_extensions.conf`, and are enabled with `RUN_ASTERISK=1`.

## License

GNU General Public License version 2 or later (GPL-2.0-or-later), the same as PJSIP, which
the bridge builds on. The full text is in [LICENSE](LICENSE).
