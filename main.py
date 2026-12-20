import asyncio
import logging
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Optional

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes
from telethon import TelegramClient, events, errors
from telethon.sessions import StringSession
from telethon.tl.types import Message

load_dotenv()
logging.basicConfig(
    level=getattr(logging, os.getenv("LOG_LEVEL", "INFO").upper(), logging.INFO),
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
log = logging.getLogger("afb")

API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
SESSION_STRING = os.environ["SESSION_STRING"]
ADMIN_IDS = {int(x.strip()) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip()}
DB_PATH = os.getenv("DATABASE_PATH", "afb.sqlite3")

if not ADMIN_IDS:
    raise RuntimeError("Set at least one numeric Telegram user ID in ADMIN_IDS")


class Store:
    def __init__(self, path: str):
        self.path = path
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript("""
        CREATE TABLE IF NOT EXISTS routes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source_id INTEGER NOT NULL,
            source_label TEXT NOT NULL,
            dest_id INTEGER NOT NULL,
            dest_label TEXT NOT NULL,
            mode TEXT NOT NULL CHECK(mode IN ('forward','copy')),
            active INTEGER NOT NULL DEFAULT 1,
            last_id INTEGER NOT NULL DEFAULT 0,
            backfill INTEGER NOT NULL DEFAULT 1,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE(source_id, dest_id)
        );
        CREATE TABLE IF NOT EXISTS sent (
            route_id INTEGER NOT NULL REFERENCES routes(id) ON DELETE CASCADE,
            source_msg_id INTEGER NOT NULL,
            dest_msg_id INTEGER,
            sent_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(route_id, source_msg_id)
        );
        """)
        self.db.commit()

    def add_route(self, source, source_label, dest, dest_label, mode):
        cur = self.db.execute(
            "INSERT INTO routes(source_id,source_label,dest_id,dest_label,mode) VALUES(?,?,?,?,?)",
            (source, source_label, dest, dest_label, mode),
        )
        self.db.commit()
        return cur.lastrowid

    def routes(self):
        return self.db.execute("SELECT * FROM routes ORDER BY id").fetchall()

    def route(self, rid):
        return self.db.execute("SELECT * FROM routes WHERE id=?", (rid,)).fetchone()

    def set(self, rid, field, value):
        if field not in {"active", "mode", "backfill"}:
            raise ValueError("Invalid route field")
        self.db.execute(f"UPDATE routes SET {field}=? WHERE id=?", (value, rid))
        self.db.commit()

    def remove(self, rid):
        cur = self.db.execute("DELETE FROM routes WHERE id=?", (rid,))
        self.db.commit()
        return cur.rowcount > 0

    def was_sent(self, rid, msg_id):
        return self.db.execute(
            "SELECT 1 FROM sent WHERE route_id=? AND source_msg_id=?", (rid, msg_id)
        ).fetchone() is not None

    def mark_sent(self, rid, msg_id, dest_msg_id):
        self.db.execute(
            "INSERT OR IGNORE INTO sent(route_id,source_msg_id,dest_msg_id) VALUES(?,?,?)",
            (rid, msg_id, dest_msg_id),
        )
        self.db.execute(
            "UPDATE routes SET last_id=MAX(last_id,?) WHERE id=?", (msg_id, rid)
        )
        self.db.commit()

    def close(self):
        self.db.close()


@dataclass
class RouteTask:
    task: Optional[asyncio.Task] = None


class AFB:
    def __init__(self):
        self.store = Store(DB_PATH)
        self.client = TelegramClient(StringSession(SESSION_STRING), API_ID, API_HASH)
        self.app = Application.builder().token(BOT_TOKEN).build()
        self.tasks: dict[int, RouteTask] = {}
        self.route_locks: dict[int, asyncio.Lock] = {}
        self.stopping = False
        self._register_handlers()

    def _register_handlers(self):
        for command, callback in [
            ("start", self.start_cmd), ("help", self.help_cmd),
            ("add", self.add_cmd), ("list", self.list_cmd),
            ("mode", self.mode_cmd), ("backfill", self.backfill_cmd),
            ("pause", self.pause_cmd), ("resume", self.resume_cmd),
            ("remove", self.remove_cmd), ("status", self.status_cmd),
        ]:
            self.app.add_handler(CommandHandler(command, callback))

    async def admin_only(self, update: Update) -> bool:
        user = update.effective_user
        if not user or user.id not in ADMIN_IDS:
            if update.effective_message:
                await update.effective_message.reply_text("⛔ You are not authorized to use AFB.")
            return False
        return True

    async def reply(self, update, text):
        if update.effective_message:
            await update.effective_message.reply_text(text)

    async def start_cmd(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_only(update): return
        await self.reply(update, "AFB is online. Use /help to see commands.")

    async def help_cmd(self, update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not await self.admin_only(update): return
        await self.reply(update,
            "AFB commands:\n"
            "/add SOURCE DESTINATION [forward|copy]\n"
            "/list\n/mode ROUTE_ID forward|copy\n"
            "/backfill ROUTE_ID\n/pause ROUTE_ID\n/resume ROUTE_ID\n"
            "/remove ROUTE_ID\n/status\n\n"
            "Example: /add @source @destination forward")

    async def resolve_peer(self, value):
        value = value.strip()
        # Accept usernames, t.me links, and numeric peer IDs.
        value = re.sub(r"^https?://t\.me/", "", value).strip("/")
        if value.startswith("+") or value.startswith("joinchat/"):
            raise ValueError("Join the private channel with your Telegram account first, then use its numeric ID or public username.")
        return await self.client.get_entity(int(value) if re.fullmatch(r"-?\d+", value) else value)

    async def add_cmd(self, update, context):
        if not await self.admin_only(update): return
        if len(context.args) not in (2, 3):
            await self.reply(update, "Usage: /add SOURCE DESTINATION [forward|copy]"); return
        mode = context.args[2].lower() if len(context.args) == 3 else "forward"
        if mode not in ("forward", "copy"):
            await self.reply(update, "Mode must be forward or copy."); return
        try:
            src = await self.resolve_peer(context.args[0])
            dst = await self.resolve_peer(context.args[1])
            if not hasattr(src, "id") or not hasattr(dst, "id"):
                raise ValueError("Could not resolve both channels.")
            rid = self.store.add_route(
                int(src.id), getattr(src, "title", str(src.id)),
                int(dst.id), getattr(dst, "title", str(dst.id)), mode
            )
            await self.reply(update, f"✅ Route #{rid} added. Historical backfill is starting.")
            self.start_route(rid)
        except sqlite3.IntegrityError:
            await self.reply(update, "That source → destination route already exists.")
        except Exception as exc:
            log.exception("Could not add route")
            await self.reply(update, f"Could not add route: {type(exc).__name__}: {exc}")

    async def list_cmd(self, update, context):
        if not await self.admin_only(update): return
        rows = self.store.routes()
        if not rows:
            await self.reply(update, "No routes yet. Add one with /add."); return
        lines = []
        for r in rows:
            state = "active" if r["active"] else "paused"
            lines.append(f'#{r["id"]} {r["source_label"]} → {r["dest_label"]} | {r["mode"]} | {state} | checkpoint {r["last_id"]}')
        await self.reply(update, "\n".join(lines))

    async def mode_cmd(self, update, context):
        if not await self.admin_only(update): return
        if len(context.args) != 2 or context.args[1].lower() not in ("forward", "copy"):
            await self.reply(update, "Usage: /mode ROUTE_ID forward|copy"); return
        try: rid = int(context.args[0])
        except ValueError:
            await self.reply(update, "Route ID must be a number."); return
        if not self.store.route(rid):
            await self.reply(update, "Route not found."); return
        self.store.set(rid, "mode", context.args[1].lower())
        await self.reply(update, f"Route #{rid} mode set to {context.args[1].lower()}.")

    async def backfill_cmd(self, update, context):
        if not await self.admin_only(update): return
        await self._route_action(update, context, "backfill")

    async def pause_cmd(self, update, context):
        if not await self.admin_only(update): return
        await self._route_action(update, context, "pause")

    async def resume_cmd(self, update, context):
        if not await self.admin_only(update): return
        await self._route_action(update, context, "resume")

    async def _route_action(self, update, context, action):
        if len(context.args) != 1:
            await self.reply(update, f"Usage: /{action} ROUTE_ID"); return
        try: rid = int(context.args[0])
        except ValueError:
            await self.reply(update, "Route ID must be a number."); return
        if not self.store.route(rid):
            await self.reply(update, "Route not found."); return
        if action == "pause":
            self.store.set(rid, "active", 0)
            await self.reply(update, f"Route #{rid} paused.")
        else:
            self.store.set(rid, "active", 1)
            self.start_route(rid)
            await self.reply(update, f"Route #{rid} resumed.")

    async def remove_cmd(self, update, context):
        if not await self.admin_only(update): return
        if len(context.args) != 1:
            await self.reply(update, "Usage: /remove ROUTE_ID"); return
        try: rid = int(context.args[0])
        except ValueError:
            await self.reply(update, "Route ID must be a number."); return
        entry = self.tasks.get(rid)
        if entry and entry.task and not entry.task.done():
            entry.task.cancel()
        if self.store.remove(rid):
            await self.reply(update, f"Route #{rid} and its duplicate history were removed.")
        else:
            await self.reply(update, "Route not found.")

    async def status_cmd(self, update, context):
        if not await self.admin_only(update): return
        active = sum(1 for r in self.store.routes() if r["active"])
        running = sum(1 for x in self.tasks.values() if x.task and not x.task.done())
        await self.reply(update, f"AFB online\nRoutes: {len(self.store.routes())}\nActive: {active}\nWorkers: {running}")

    def start_route(self, rid):
        entry = self.tasks.setdefault(rid, RouteTask())
        if entry.task and not entry.task.done():
            return
        entry.task = asyncio.create_task(self.backfill_worker(rid), name=f"afb-route-{rid}")

    async def deliver(self, route, msg: Message):
        rid = route["id"]
        if self.store.was_sent(rid, msg.id):
            return
        dest = await self.client.get_input_entity(route["dest_id"])
        source = await self.client.get_input_entity(route["source_id"])
        for attempt in range(5):
            try:
                if route["mode"] == "forward":
                    sent = await self.client.forward_messages(dest, msg, from_peer=source)
                    dest_id = sent.id if isinstance(sent, Message) else (sent[0].id if sent else None)
                else:
                    sent = await self.client.send_message(dest, msg) if not msg.media else await self.client.send_file(
                        dest, msg.media, caption=msg.message or "", formatting_entities=msg.entities
                    )
                    dest_id = sent.id if isinstance(sent, Message) else None
                self.store.mark_sent(rid, msg.id, dest_id)
                return
            except errors.FloodWaitError as exc:
                wait = min(int(exc.seconds) + 1, 3600)
                log.warning("FloodWait %ss on route %s", wait, rid)
                await asyncio.sleep(wait)
            except (errors.ServerError, errors.RPCError) as exc:
                if attempt == 4: raise
                delay = min(2 ** attempt, 30)
                log.warning("Telegram RPC error on route %s (%s); retry in %ss", rid, exc, delay)
                await asyncio.sleep(delay)

    async def backfill_worker(self, rid):
        lock = self.route_locks.setdefault(rid, asyncio.Lock())
        async with lock:
            try:
                while not self.stopping:
                    route = self.store.route(rid)
                    if not route or not route["active"]:
                        return
                    source = await self.client.get_input_entity(route["source_id"])
                    checkpoint = int(route["last_id"])
                    found = False
                    async for msg in self.client.iter_messages(source, min_id=checkpoint, reverse=True):
                        latest = self.store.route(rid)
                        if not latest or not latest["active"] or self.stopping:
                            return
                        if msg.id <= checkpoint or msg.action:
                            continue
                        found = True
                        try:
                            await self.deliver(latest, msg)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            log.exception("Delivery failed route=%s source_message=%s; checkpoint unchanged", rid, msg.id)
                            await asyncio.sleep(5)
                            return
                    # A complete pass caught up. Live updates are handled by the event listener.
                    if not found:
                        return
                    # Iterate again to catch posts arriving while the first pass ran.
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("Backfill worker failed for route %s", rid)

    async def on_new_message(self, event):
        if not event.is_channel:
            return
        source_id = int(event.chat_id)
        routes = [r for r in self.store.routes() if int(r["source_id"]) == source_id and r["active"]]
        for route in routes:
            try:
                await self.deliver(route, event.message)
            except Exception:
                log.exception("Live delivery failed route=%s message=%s", route["id"], event.message.id)

    async def run(self):
        await self.client.start()
        me = await self.client.get_me()
        log.info("Telethon session connected as %s (%s)", getattr(me, "username", None), me.id)
        self.client.add_event_handler(self.on_new_message, events.NewMessage(chats=None))
        # Start all persisted active routes; workers resume from their saved checkpoint.
        for route in self.store.routes():
            if route["active"]:
                self.start_route(route["id"])
        await self.app.initialize()
        await self.app.start()
        await self.app.updater.start_polling(drop_pending_updates=True)
        log.info("AFB bot polling started")
        try:
            await self.client.run_until_disconnected()
        finally:
            self.stopping = True
            for item in self.tasks.values():
                if item.task and not item.task.done():
                    item.task.cancel()
            await asyncio.gather(*(x.task for x in self.tasks.values() if x.task), return_exceptions=True)
            await self.app.updater.stop()
            await self.app.stop()
            await self.app.shutdown()
            await self.client.disconnect()
            self.store.close()


async def main():
    service = AFB()
    await service.run()


if __name__ == "__main__":
    asyncio.run(main())
