<table align="center">
  <tr>
    <td align="center" width="300"><h1><a href="README.MD"><img src="https://github.githubassets.com/images/icons/emoji/unicode/1f1f7-1f1fa.png" width="32" height="32" alt=""><br>Русский</a></h1></td>
    <td align="center" width="300"><h1><a href="README.en.md"><img src="https://github.githubassets.com/images/icons/emoji/unicode/1f1ec-1f1e7.png" width="32" height="32" alt=""><br>English</a></h1></td>
  </tr>
</table>

# Agent Bedolaga

An independent service Telegram satellite for YadrenoAdmin: administer your server,
configure an installed Bedolaga instance and ask questions about it.
Two modes are available: Administration and Bedolaga configuration.

Requires Linux/systemd, Python 3.11+, a separate Telegram bot token and a Bedolaga-type
Hub key. The service runs as root. Installation, connections and maintenance are
covered in the [administrator guide](ADMIN_GUIDE.en.md); conversations,
commands and attachments are described in the [bot guide](YAADMIN_GUIDE.en.md).

The client and adapters are implemented. Local checks and a limited test setup
using a real Hub do not establish readiness of the public release, compatibility
with every Bedolaga version, or real Telegram/payment/VPN integration. Installation
from public main becomes available after the owner separately publishes a release.

To install, run this in Bash as root (`curl` must be installed):

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/plushkinv/Agent-Bedolaga/main/install.sh) --language en
```

Without `--language`, the first step asks you to choose **Русский** or **English**.
The selected language applies to the agent interface, installer and CLI. For
installation without prompts, supply the token and administrator IDs (separate
multiple IDs with commas):

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/plushkinv/Agent-Bedolaga/main/install.sh) install 'BOT_TOKEN' 'ADMIN_IDS' --language en < /dev/null
```

Headless installation defaults to Russian when the language flag is omitted.
You can configure the Hub key later. Updates preserve the selected language;
there is no language switch after installation. AI replies follow the language
of your request; Hub service messages are displayed as received. The managed
Bedolaga installation has its own language settings.

## 📈 Promotion and updates

### Promoting your VPN bot

Add [Ya.Footer](https://yadreno.ru/footer/) to your Telegram channel and configure
a signature linking to your Bedolaga VPN bot. Ya.Footer automatically adds it
to posts so readers can easily find your service.

### Following updates

Subscribe to [Yadreno.ru](https://t.me/YadrenoRu) for news about the author's
projects, new features and fixes.

In a private chat with Agent Bedolaga, open `/settings`, check for updates and
choose the version to install. Finish current requests first. By default,
the agent also checks daily and notifies you of a stable version; you choose
when to install it. See the [agent update guide](ADMIN_GUIDE.en.md#updating-the-agent).

## 💬 Questions and discussion

Ask [YadrenoAdmin](https://t.me/YadrenoAdmin_Bot) about installing the agent,
administering your server or configuring Bedolaga. The same bot provides access
to a private chat for human support, sharing experience and discussing feature requests.

Discussion topics include connecting Bedolaga, configuring the bot and Cabinet,
server maintenance and promoting your VPN service.

## 👤 Author and support

**Agent Bedolaga developer:** [Plushkin Blog](https://t.me/plushkin_blog).

I am raising funds to develop an MMORTS game with a fair economy and no pay-to-win:
no paid gameplay advantages, exclusive items or unlimited resources. I appreciate
your support — even 100 RUB helps the project move forward.

- 💳 **Russian bank cards:** [support via YooMoney](https://yoomoney.ru/fundraise/1GJ73GGRJBC.260318).
- 💰 **USDT (TON/BSC/ARBITRUM):** [support via Ya.Seller](https://t.me/Ya_SellerBot?start=item-40).
