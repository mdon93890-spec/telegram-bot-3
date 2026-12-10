# GitHub ও Render দিয়ে বট চালানোর নিয়ম

## ১. নতুন বট টোকেন
Telegram এ @BotFather থেকে `/newbot` দিয়ে নতুন টোকেন নিন। পুরনো বটের টোকেন ব্যবহার করবেন না;
এক টোকেনে দুই জায়গায় বট চললে `Conflict` এরর আসে।

## ২. GitHub
নতুন একটি **Private** রিপোজিটরি খুলে `momin.py`, `requirements.txt`, `README.md` আপলোড করুন।

## ৩. MongoDB (ডাটা যেন না মোছে)
MongoDB Atlas এ ফ্রি ক্লাস্টার বানিয়ে connection string কপি করুন।
Atlas এর **Network Access** এ `0.0.0.0/0` যোগ করুন, নইলে Render থেকে সংযোগ হবে না।

## ৪. Render
**New → Web Service** → আপনার রিপোজিটরি বেছে নিন।

| ঘর | মান |
|---|---|
| Language | Python 3 |
| Build Command | `pip install -r requirements.txt` |
| Start Command | `python momin.py` |
| Instance Type | Free |

**Environment Variables:**

| নাম | মান |
|---|---|
| `BOT_TOKEN` | নতুন বটের টোকেন (অবশ্যই) |
| `ADMIN_ID` | আপনার Telegram আইডি |
| `MONGODB_URI` | Atlas এর connection string |
| `MONGODB_DB` | ডাটাবেসের নাম, যেমন `gmail_bot` (পুরনো বটের থেকে আলাদা রাখুন) |
| `PYTHON_VERSION` | `3.12.8` |

## ৫. প্রথমবার চালুর পর (অ্যাডমিন হিসেবে)
- বটে `/start` দিন, তারপর `/admin`
- `/addtask` দিয়ে জিমেইল কাজ যোগ করুন
- `/prices` থেকে দাম ও সাপোর্ট আইডি ঠিক করুন
- নতুন ইউজারকে বোনাস দিতে চাইলে: `/setprice newbonus 1.30` (এখন বন্ধ আছে)

## যা কোডে বসানো আছে (দরকার হলে বদলান)
- `BINANCE_UID` ও `USDT_BEP20_ADDRESS`: ডলার বিক্রিতে ইউজার এখানে টাকা পাঠায়
- সাপোর্ট আইডি: `mominboss006` (`/prices` থেকে বদলানো যায়)
- `ADMIN_ID` না দিলে কোডে থাকা পুরনো আইডিটি অ্যাডমিন হবে

Render এর ফ্রি সার্ভিস কিছুক্ষণ ব্যবহার না হলে ঘুমিয়ে যায়। কোডে নিজেকে পিং করার ব্যবস্থা আছে;
তারপরও বট থেমে গেলে UptimeRobot দিয়ে Render এর লিংকটি পিং করুন।
