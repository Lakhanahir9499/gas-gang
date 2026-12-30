"""Gas Gang: authoritative multiplayer rafting server (FastAPI + WebSocket)."""
import asyncio
import json
import math
import os
import random
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse

TICK = 1 / 30
RADIUS = 1.35
MAX_PLAYERS = 4
MAX_ROOMS = 60
REJOIN_SECS = 30
STAMINA_COST = 15
STAMINA_REGEN = 22
COOLDOWN = 0.22
RATE_LIMIT = 0.05  # min seconds between bursts per player

rooms = {}


def make_level(n):
    rng = random.Random(1000 + n * 7)
    length = 120 + n * 35
    half = max(6.5, 9.0 - (n - 1) * 0.35)
    obstacles, pools, checkpoints = [], [], []
    y = 18.0
    while y < length - 15:
        for _ in range(1 + n):
            x = rng.uniform(-half + 1.2, half - 1.2)
            r = rng.uniform(0.6, 1.25)
            oy = y + rng.uniform(-3, 3)
            if abs(x) < half - r - 0.5:
                obstacles.append({"x": round(x, 2), "y": round(oy, 2),
                                  "r": round(r, 2), "t": rng.choice(["rock", "rock", "log"])})
        if rng.random() < 0.22 + n * 0.03:
            pools.append({"x": round(rng.uniform(-4, 4), 2), "y": round(y + 4, 2), "r": 2.8})
        if y > 20:
            checkpoints.append(round(y, 2))
        y += 11 - n * 0.4
    checkpoints = sorted(set(checkpoints))
    return {"n": n, "length": length, "half": half, "obstacles": obstacles,
            "pools": pools, "checkpoints": checkpoints}


class Room:
    def __init__(self, code, public, solo):
        self.code, self.public, self.solo = code, public, solo
        self.players = {}
        self.level_n = 1
        self.level = make_level(1)
        self.state = "lobby"   # lobby/ready/play/done
        self.ready = set()
        self.reset_raft()

    def reset_raft(self, cp_y=None):
        y0 = 0.0 if cp_y is None else cp_y
        self.x = 0.0
        self.y = y0
        self.a = 0.0
        self.vx = self.vy = self.w = 0.0
        self.time = 0.0
        self.bumps = 0
        self.respawn_y = y0
        self.checkpoint_idx = 0
        self.failed = False
        self.fail_reason = ""
        self.stuck_t = 0.0

    def connected(self):
        return [p for p in self.players.values() if p["ws"]]

    def host_slot(self):
        live = self.connected()
        return min(live, key=lambda p: p["slot"])["slot"] if live else -1

    def info(self):
        return {"type": "room", "code": self.code, "state": self.state, "solo": self.solo,
                "level": self.level_n, "host": self.host_slot(), "ready": sorted(self.ready),
                "players": [{"slot": p["slot"], "name": p["name"], "online": bool(p["ws"]),
                             "skin": p.get("skin", 0)} for p in self.players.values()]}

    async def send_all(self, msg):
        data = json.dumps(msg)

        async def one(ws):
            try:
                await asyncio.wait_for(ws.send_text(data), 1)
            except Exception:
                pass

        await asyncio.gather(*(one(p["ws"]) for p in self.connected()))

    async def start(self):
        self.level = make_level(self.level_n)
        self.reset_raft(0.0)
        self.state = "play"
        self.ready = set()
        for p in self.players.values():
            p["stamina"], p["cool"], p["press"] = 100.0, 0.0, set()
            p["last_burst"] = 0.0
        await self.send_all({"type": "level", "level": self.level, "n": self.level_n})
        await self.send_all(self.info())

    def thrust(self, side, end):
        fwd = 3.6 if end == 1 else -2.4
        self.vx += math.sin(self.a) * fwd
        self.vy += math.cos(self.a) * fwd
        self.w += -side * end * 1.1

    def step(self):
        self.time += TICK
        bursts = []
        events = []
        for p in self.players.values():
            p["cool"] = max(0.0, p["cool"] - TICK)
            p["stamina"] = min(100.0, p["stamina"] + STAMINA_REGEN * TICK)
            presses = p["press"]
            now = self.time
            if presses and p["cool"] <= 0 and p["stamina"] >= STAMINA_COST:
                if now - p.get("last_burst", 0) >= RATE_LIMIT:
                    if self.solo or len(self.players) == 1:
                        fired = [(s, 1) for s in presses]
                    else:
                        fired = [((-1 if p["slot"] % 2 == 0 else 1), 1 if p["slot"] < 2 else -1)]
                        # map slot to SLOTS
                        slots_map = [(-1, 1), (1, 1), (-1, -1), (1, -1)]
                        fired = [slots_map[p["slot"]]]
                    for side, end in fired:
                        self.thrust(side, end)
                        bursts.append((p["slot"], side, end))
                    p["stamina"] -= STAMINA_COST
                    p["cool"] = COOLDOWN
                    p["last_burst"] = now
                    p["press"] = set()
            elif p["cool"] <= 0:
                p["press"] = set()

        # water current
        self.vy += 1.1 * TICK
        for pool in self.level["pools"]:
            dx, dy = pool["x"] - self.x, pool["y"] - self.y
            d = math.hypot(dx, dy)
            if 0.1 < d < pool["r"]:
                self.vx += dx / d * 3.2 * TICK
                self.vy += dy / d * 3.2 * TICK
                self.w += 2.8 * TICK

        drag = 0.974
        self.vx *= drag
        self.vy *= drag
        self.w *= 0.92
        self.x += self.vx * TICK
        self.y += self.vy * TICK
        self.a += self.w * TICK
        self.a *= 0.995

        half = self.level["half"]
        # banks
        if abs(self.x) > half - RADIUS:
            self.x = math.copysign(half - RADIUS, self.x)
            self.vx *= -0.45
            self.bumps += 1
            if abs(self.vx) + abs(self.vy) > 4.5:
                self._fail("bank")
        if self.y < -4:
            self.y, self.vy = -4, abs(self.vy) * 0.5

        # obstacles
        for o in self.level["obstacles"]:
            dx, dy = self.x - o["x"], self.y - o["y"]
            d = math.hypot(dx, dy)
            need = RADIUS + o["r"]
            if d < need:
                nx, ny = (dx / d, dy / d) if d > 0.001 else (0.0, -1.0)
                self.x, self.y = o["x"] + nx * need, o["y"] + ny * need
                into = self.vx * nx + self.vy * ny
                if into < 0:
                    self.vx -= 1.6 * into * nx
                    self.vy -= 1.6 * into * ny
                    if into < -1.8:
                        self.bumps += 1
                        self.w += nx * 0.9
                        if abs(into) > 3.2:
                            self._fail("obstacle")

        # stuck detection
        if abs(self.vx) + abs(self.vy) < 0.25:
            self.stuck_t += TICK
        else:
            self.stuck_t = 0.0
        if self.stuck_t > 4.0:
            self._fail("stuck")
            self.stuck_t = 0.0

        # checkpoints
        for cp in self.level["checkpoints"]:
            if cp > self.respawn_y and self.y >= cp:
                self.respawn_y = cp
                events.append(("checkpoint", cp))

        if self.failed:
            # respawn
            ry = self.respawn_y
            self.x = 0.0
            self.y = ry
            self.a = self.vx = self.vy = self.w = 0.0
            self.failed = False
            events.append(("respawn", ry))
            return bursts, events, False

        if self.y >= self.level["length"]:
            self.state = "done"
            stars = 3 if (self.time < 50 + self.level_n * 15 and self.bumps < 8) else \
                    2 if (self.time < 75 + self.level_n * 20) else 1
            events.append(("finish", stars))
            return bursts, events, True

        return bursts, events, False

    def _fail(self, reason):
        self.failed = True
        self.fail_reason = reason

    def snapshot(self, bursts, events):
        return {"type": "state", "x": round(self.x, 2), "y": round(self.y, 2),
                "a": round(self.a, 3), "time": round(self.time, 2), "bumps": self.bumps,
                "stamina": {p["slot"]: int(p["stamina"]) for p in self.players.values()},
                "bursts": bursts, "events": events, "respawn_y": self.respawn_y}


async def game_loop():
    nxt = time.monotonic()
    while True:
        for code, room in list(rooms.items()):
            try:
                now = time.monotonic()
                gone = [t for t, p in room.players.items()
                        if not p["ws"] and now - p["left"] > REJOIN_SECS]
                for t in gone:
                    del room.players[t]
                if not room.players:
                    rooms.pop(code, None)
                    continue
                if gone:
                    # host migration handled by host_slot() dynamically
                    await room.send_all(room.info())
                if room.state == "play" and room.connected():
                    bursts, events, done = room.step()
                    await room.send_all(room.snapshot(bursts, events))
                    if done:
                        await room.send_all({"type": "done", "time": round(room.time, 2),
                                             "bumps": room.bumps, "level": room.level_n})
                        await room.send_all(room.info())
            except Exception as e:
                print("room error", code, repr(e))
        nxt += TICK
        delay = nxt - time.monotonic()
        if delay < 0:
            nxt, delay = time.monotonic(), 0
        await asyncio.sleep(delay)


@asynccontextmanager
async def lifespan(_app):
    task = asyncio.create_task(game_loop())
    yield
    task.cancel()


app = FastAPI(lifespan=lifespan)


@app.get("/")
def index():
    return FileResponse(Path(__file__).parent / "static" / "index.html")


@app.get("/health")
def health():
    return {"ok": True}


def ice_servers():
    servers = [{"urls": "stun:stun.l.google.com:19302"}]
    urls = os.getenv("TURN_URLS", "")
    if urls:
        servers.append({"urls": [u.strip() for u in urls.split(",")],
                        "username": os.getenv("TURN_USER", ""),
                        "credential": os.getenv("TURN_PASS", "")})
    return servers


def pick_room(msg):
    mode = msg.get("mode")
    if mode == "join":
        room = rooms.get(str(msg.get("code", "")).upper())
        if not room or room.solo:
            return None, "Room nahi mila"
        return room, None
    if mode == "quick":
        for room in rooms.values():
            if room.public and room.state == "lobby" and len(room.players) < MAX_PLAYERS:
                return room, None
    if len(rooms) >= MAX_ROOMS:
        return None, "Server full"
    code = "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(5))
    solo = mode == "solo"
    public = (mode == "quick")
    room = rooms[code] = Room(code, public=public, solo=solo)
    if mode == "create":
        room.public = False
    return room, None


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    room = player = None
    last_msg_time = 0.0
    try:
        while True:
            raw = await ws.receive_text()
            if len(raw) > 20000:
                continue
            now = time.monotonic()
            # rate limit messages
            if now - last_msg_time < 0.01:
                continue
            last_msg_time = now
            try:
                msg = json.loads(raw)
                kind = msg.get("type")
            except (ValueError, AttributeError):
                continue

            if kind == "ping":
                await ws.send_text('{"type":"pong"}')
                continue
            if kind == "join" and not player:
                token = str(msg.get("token", ""))
                old = next(((r, r.players[token]) for r in rooms.values() if token in r.players), None)
                if msg.get("mode") == "rejoin":
                    if not old:
                        await ws.send_text(json.dumps({"type": "error", "text": "Room khatam"}))
                        continue
                    room, player = old
                    player["ws"] = ws
                else:
                    target, err = pick_room(msg)
                    if err:
                        await ws.send_text(json.dumps({"type": "error", "text": err}))
                        continue
                    if len(target.players) >= (1 if target.solo else MAX_PLAYERS):
                        await ws.send_text(json.dumps({"type": "error", "text": "Room full"}))
                        continue
                    room = target
                    token = secrets.token_hex(12)
                    used = {p["slot"] for p in room.players.values()}
                    slot = next(i for i in range(MAX_PLAYERS) if i not in used)
                    name = str(msg.get("name") or "Frog").strip()[:14] or "Frog"
                    skin = int(msg.get("skin", 0)) if isinstance(msg.get("skin"), int) else 0
                    player = room.players[token] = {"ws": ws, "slot": slot, "name": name,
                                                    "left": 0, "stamina": 100.0, "cool": 0.0,
                                                    "press": set(), "last_burst": 0.0,
                                                    "ready": False, "skin": skin}
                peers = [p["slot"] for p in room.connected() if p is not player]
                await ws.send_text(json.dumps({"type": "welcome", "token": token, "slot": player["slot"],
                                               "peers": peers, "ice": ice_servers()}))
                if room.state != "lobby":
                    await ws.send_text(json.dumps({"type": "level", "level": room.level, "n": room.level_n}))
                await room.send_all(room.info())
                if room.solo and room.state == "lobby":
                    await room.start()
                continue
            if not player or player["ws"] is not ws:
                continue
            if kind == "burst" and room.state == "play":
                side = msg.get("side")
                if side in (-1, 1):
                    player["press"].add(side)
            elif kind == "ready":
                player["ready"] = bool(msg.get("ready", True))
                if player["ready"]:
                    room.ready.add(player["slot"])
                else:
                    room.ready.discard(player["slot"])
                # auto start if all ready and host
                if (room.state == "lobby" and len(room.ready) == len(room.players)
                        and len(room.players) >= 1 and player["slot"] == room.host_slot()):
                    await room.start()
                await room.send_all(room.info())
            elif kind == "level" and room.state != "play" and player["slot"] == room.host_slot():
                n = msg.get("n")
                if isinstance(n, int) and 1 <= n <= 6:
                    room.level_n = n
                    await room.send_all(room.info())
            elif kind == "start" and room.state != "play" and player["slot"] == room.host_slot():
                await room.start()
            elif kind == "signal":
                for other in room.connected():
                    if other["slot"] == msg.get("to") and other is not player:
                        await other["ws"].send_text(json.dumps(
                            {"type": "signal", "from": player["slot"], "data": msg.get("data")}))
            elif kind == "leave":
                for token, p in list(room.players.items()):
                    if p is player:
                        del room.players[token]
                await room.send_all(room.info())
                room = player = None
            elif kind == "skin":
                sk = msg.get("skin")
                if isinstance(sk, int) and 0 <= sk < 6:
                    player["skin"] = sk
                await room.send_all(room.info())
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if player and player["ws"] is ws:
            player["ws"] = None
            player["left"] = time.monotonic()
            try:
                await room.send_all(room.info())
            except Exception:
                pass


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
