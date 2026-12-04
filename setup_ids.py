"""List IDs needed by the owner before the bot is started."""
import argparse
import json
from pathlib import Path

from bot import Pecron, Telegram, flag
from constants import REGIONS


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", choices=("pecron", "telegram"))
    parser.add_argument("--config", type=Path, default=Path("config.json"))
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))

    if args.source == "telegram":
        # A first message in a private chat supplies its numeric ID. Calling
        # getUpdates without an offset leaves the updates available to the bot.
        telegram = Telegram(config["telegram"]["token"], 0)
        updates = telegram.call("getUpdates", {"timeout": 0, "allowed_updates": ["message"]})
        ids = sorted({update["message"]["chat"]["id"] for update in updates
                      if update.get("message", {}).get("chat", {}).get("type") == "private"})
        for chat_id in ids:
            print(chat_id)
        if not ids:
            parser.exit(1, "Отправьте боту /start в личном чате и повторите команду.\n")
        return

    cloud = Pecron(config["pecron"])
    region = REGIONS[cloud.config["region"]]
    cloud.authenticate(region)
    for page in range(1, 21):
        url = region["base_url"] + f"/v2/binding/enduserapi/userDeviceList?pageNum={page}&pageSize=100"
        result = cloud.request(url, cloud.session["token"], "devices")
        for device in result.get("list", []):
            entry = {"model": device.get("productName"), "product_key": device.get("productKey"),
                     "device_key": device.get("deviceKey"), "online": flag(device.get("onlineStatus"))}
            print(json.dumps(entry, ensure_ascii=False))
        if page >= int(result.get("pages", 1)):
            break


if __name__ == "__main__":
    main()
