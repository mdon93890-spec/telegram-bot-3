# MaxBot – Render এ চালানোর নিয়ম

## ১. GitHub এ আপলোড
এই ফোল্ডারের ৫টি ফাইল (main.py, requirements.txt, render.yaml, .gitignore, README.md) একটা GitHub রিপোজিটরিতে আপলোড করুন।

## ২. Render এ ডিপ্লয়
1. Render → New → **Web Service** → GitHub রিপো সিলেক্ট করুন
   (অথবা New → Blueprint দিলে render.yaml থেকে অটো সেট হবে)
2. Build Command: `pip install -r requirements.txt`
3. Start Command: `python main.py`
4. **Environment Variables** এ বসান:

| নাম | মান |
|---|---|
| `BOT_TOKEN` | BotFather থেকে পাওয়া টোকেন (বাধ্যতামূলক) |
| `MONGODB_URI` | MongoDB Atlas লিংক (দিন, নইলে রিস্টার্টে ইউজারের ডাটা মুছে যাবে) |
| `SECOND_ADMIN_ID` | দ্বিতীয় অ্যাডমিনের টেলিগ্রাম আইডি (ঐচ্ছিক, একাধিক হলে কমা দিয়ে) |

প্রধান অ্যাডমিন `8274424703` কোডে ফিক্সড।

## ৩. চ্যানেল
বটকে **@maxbot89** ও **@maxbot99** দুই চ্যানেলেরই **Admin** বানাতে হবে, নইলে জয়েন চেক কাজ করবে না।

## ৪. অ্যাডমিন কমান্ড
/admin /prices /backup /restore /info /users /add /cut /refund /cutnotice /msg /aimsg /notice /bc /paid
