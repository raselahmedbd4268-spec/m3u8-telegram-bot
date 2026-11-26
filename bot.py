import asyncio
import os
import threading
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
import requests
from telegram import Update
from telegram.ext import ApplicationBuilder, CommandHandler, ContextTypes

BOT_TOKEN = os.getenv("BOT_TOKEN", "9253680729:AAFWOIotihzTHR_YSx-LeiMQ6yX9tiVC8ac")

MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2 GB
active_recordings = {}


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"OK")

    def log_message(self, format, *args):
        pass


def start_health_server():
    port = int(os.getenv("PORT", "10000"))
    server = HTTPServer(("0.0.0.0", port), HealthHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()


def format_mb(num_bytes: int) -> str:
    return f"{num_bytes / (1024 * 1024):.2f} MB"


def get_gofile_server() -> str:
    res = requests.get("https://api.gofile.io/servers", timeout=15)
    res.raise_for_status()
    data = res.json()
    if data.get("status") == "ok" and data.get("data", {}).get("servers"):
        return data["data"]["servers"][0]["name"]
    raise RuntimeError("Gofile সার্ভার পাওয়া যায়নি।")


def upload_to_gofile(file_path: str) -> str:
    server = get_gofile_server()
    upload_url = f"https://{server}.gofile.io/uploadFile"
    with open(file_path, "rb") as f:
        res = requests.post(upload_url, files={"file": f}, timeout=600)
    res.raise_for_status()
    data = res.json()
    if data.get("status") == "ok":
        return data["data"]["downloadPage"]
    raise RuntimeError(f"Gofile আপলোড ব্যর্থ: {data}")


async def finish_and_upload(
    chat_id: int,
    context: ContextTypes.DEFAULT_TYPE,
    reason: str = "completed",
):
    rec = active_recordings.pop(chat_id, None)
    if not rec:
        return

    for task_key in ("timer_task", "monitor_task"):
        t = rec.get(task_key)
        if t and not t.done():
            t.cancel()

    process = rec["process"]
    filename = rec["filename"]

    if process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=10)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()

    await asyncio.sleep(1)

    if os.path.exists(filename) and os.path.getsize(filename) > 0:
        final_size = format_mb(os.path.getsize(filename))
        if reason == "stopped":
            status_text = f"রেকর্ডিং বন্ধ করা হয়েছে ({final_size})। Gofile-এ আপলোড হচ্ছে..."
        elif reason == "limit_2gb":
            status_text = f"২ GB (2048 MB) সীমা পূর্ণ হয়েছে ({final_size})। স্বয়ংক্রিয়ভাবে সেভ ও Gofile-এ আপলোড হচ্ছে..."
        else:
            status_text = f"রেকর্ডিং শেষ ({final_size})। Gofile-এ আপলোড হচ্ছে..."

        await context.bot.send_message(chat_id=chat_id, text=status_text)

        try:
            loop = asyncio.get_running_loop()
            link = await loop.run_in_executor(None, upload_to_gofile, filename)
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"আপলোড সম্পন্ন! ({final_size})\nGofile লিংক: {link}",
            )
        except Exception as e:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"Gofile আপলোডে সমস্যা হয়েছে: {e}",
            )
    else:
        await context.bot.send_message(chat_id=chat_id, text="কোনো ভিডিও ফাইল সেভ হয়নি।")

    if os.path.exists(filename):
        os.remove(filename)


async def monitor_recording(
    chat_id: int,
    filename: str,
    status_msg_id: int,
    duration: int,
    context: ContextTypes.DEFAULT_TYPE,
):
    elapsed = 0
    try:
        while chat_id in active_recordings:
            await asyncio.sleep(5)
            elapsed += 5

            if not os.path.exists(filename):
                continue

            current_size = os.path.getsize(filename)

            if current_size >= MAX_BYTES:
                await finish_and_upload(chat_id, context, reason="limit_2gb")
                return

            try:
                await context.bot.edit_message_text(
                    chat_id=chat_id,
                    message_id=status_msg_id,
                    text=(
                        f"রেকর্ডিং চলছে...\n"
                        f"বর্তমান সাইজ: {format_mb(current_size)} / 2048.00 MB\n"
                        f"সময়: {elapsed}s / {duration}s\n"
                        f"থামাতে /stop লিখুন।"
                    ),
                )
            except Exception:
                pass
    except asyncio.CancelledError:
        pass


async def wait_for_duration(chat_id: int, duration: int, context: ContextTypes.DEFAULT_TYPE):
    try:
        await asyncio.sleep(duration)
        if chat_id in active_recordings:
            await finish_and_upload(chat_id, context, reason="completed")
    except asyncio.CancelledError:
        pass


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.message.reply_text(
        "কমান্ডসমূহ:\n"
        "/record <m3u8_link> [seconds] — রেকর্ডিং শুরু (সর্বোচ্চ ২ GB পর্যন্ত)\n"
        "/stop — রেকর্ডিং থামিয়ে Gofile লিংক নেওয়া"
    )


async def record(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id

    if chat_id in active_recordings:
        await update.message.reply_text("ইতোমধ্যে একটি রেকর্ডিং চলছে। আগে /stop দিন।")
        return

    if not context.args:
        await update.message.reply_text(
            "দয়া করে .m3u8 লিংক দিন। উদাহরণ: /record https://example.com/live.m3u8 1800"
        )
        return

    m3u8_url = context.args[0]
    duration = 7200
    if len(context.args) >= 2:
        try:
            duration = int(context.args[1])
            if duration <= 0:
                raise ValueError()
        except ValueError:
            await update.message.reply_text("সময় অবশ্যই ধনাত্মক সংখ্যা (সেকেন্ডে) হতে হবে।")
            return

    filename = f"match_{uuid.uuid4().hex[:8]}.mp4"
    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        m3u8_url,
        "-t",
        str(duration),
        "-c",
        "copy",
        "-bsf:a",
        "aac_adtstoasc",
        "-movflags",
        "+faststart",
        filename,
    ]

    process = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.DEVNULL,
    )

    status_msg = await update.message.reply_text(
        f"রেকর্ডিং শুরু হয়েছে...\n"
        f"বর্তমান সাইজ: 0.00 MB / 2048.00 MB\n"
        f"সর্বোচ্চ সময়: {duration}s\n"
        f"থামাতে /stop লিখুন।"
    )

    timer_task = asyncio.create_task(wait_for_duration(chat_id, duration, context))
    monitor_task = asyncio.create_task(
        monitor_recording(chat_id, filename, status_msg.message_id, duration, context)
    )

    active_recordings[chat_id] = {
        "process": process,
        "filename": filename,
        "timer_task": timer_task,
        "monitor_task": monitor_task,
    }


async def stop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    chat_id = update.effective_chat.id
    if chat_id not in active_recordings:
        await update.message.reply_text("বর্তমানে কোনো সক্রিয় রেকর্ডিং নেই।")
        return

    await finish_and_upload(chat_id, context, reason="stopped")


if __name__ == "__main__":
    start_health_server()
    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("record", record))
    app.add_handler(CommandHandler("stop", stop))
    app.run_polling()
