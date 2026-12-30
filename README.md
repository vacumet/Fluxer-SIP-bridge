# fluxer-sip-bridge

Kopplar samtal från Asterisk till en röstkanal i Fluxer. Bryggan registrerar sig som en
SIP-anknytning. När någon ringer den går en bot in i röstkanalen, och när sista samtalet
är slut går den ut. Flera kan ringa samtidigt och hör då både kanalen och varandra.

## Status

Telefondelen är testad mot Asterisk 20: registrering, ljud åt båda håll, flera uppringare
och PIN. Fluxers gateway är testad mot en efterbildning. Ljudet i ett riktigt LiveKit-rum,
även krypterat, och Docker-bygget är ännu inte provade.

## Installation

Du behöver en egen Fluxer-instans med LiveKit, en Asterisk och en Linux-server med Docker.

    git clone https://github.com/vacumet/Fluxer-SIP-bridge.git
    cd Fluxer-SIP-bridge

1. **Boten.** Skapa en bot i Fluxer och bjud in den. Den behöver rättigheterna
   VIEW_CHANNEL, CONNECT och SPEAK i röstkanalen.
2. **Asterisk.** Lägg in `asterisk/pjsip_fluxer.conf` och `asterisk/extensions_fluxer.conf`
   i din konfiguration, byt lösenordet och kör:

       asterisk -rx "module reload res_pjsip.so"
       asterisk -rx "dialplan reload"

3. **Inställningar.** `cp .env.example .env` och fyll i.
4. **Starta.** `docker compose up -d --build` (första bygget kompilerar PJSIP).
5. **Kontrollera.** `docker compose logs -f` ska visa "Inloggad i Fluxer" och
   "Registrerad i Asterisk". Ring sedan 800.

## Nätverk

| Trafik | Port |
| --- | --- |
| SIP från Asterisk till bryggan | UDP 5062 |
| Ljud från Asterisk till bryggan | UDP 21000 och uppåt, två portar per samtal |
| Från bryggan till Fluxer | gatewayen och LiveKit, samma adresser och portar som klienterna använder |

Öppna inte 5062 mot internet. Bryggan nekar samtal från andra adresser än Asterisk.

## PIN

Med `PIN` satt svarar bryggan med en ton och väntar på koden. Tre korta låga toner betyder
fel kod. Efter tre försök läggs samtalet på. Boten går inte in i kanalen före rätt kod.

## Felsökning

| Logg | Orsak |
| --- | --- |
| `Registreringen misslyckades: 401` | Fel `SIP_USER` eller `SIP_PASSWORD` |
| `Nekar samtal från okänd adress` | Asterisk skickar från en annan adress: lägg den i `SIP_ALLOWED_PEERS` |
| `VOICE_PERMISSION_DENIED` | Boten saknar VIEW_CHANNEL eller CONNECT |
| `Fluxer svarade inte` | Fel ID, eller så är boten inte med i communityt |
| `Fluxers nya röstserver` | Kanalen använder `fluxer_voice`, som nekar botar. Stäng av den för communityt |
| Boten är i kanalen men allt är tyst | LiveKits UDP-portar nås inte, eller så saknar boten SPEAK |

`SIP_LOG_LEVEL=5` visar alla SIP-meddelanden.

## Tester

`python -m pytest tests` kör allt utom Asterisk-testerna. De kräver en lokal Asterisk på
127.0.0.1:5060 med filerna i `asterisk/` (lösenord `hemligt`) och
`tests/asterisk_test_extensions.conf`, och startas med `RUN_ASTERISK=1`.

## Licens

GNU General Public License version 2 eller senare (GPL-2.0-or-later), samma som PJSIP som
bryggan bygger på. Hela texten finns i [LICENSE](LICENSE).
