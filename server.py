"""Gas Gang: authoritative multiplayer server (FastAPI + WebSocket)."""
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
RADIUS = 1.35          # boat collision radius
MAX_PLAYERS = 4
MAX_ROOMS = 40
REJOIN_SECS = 30
WORLD_HALF = 90
# slot: (side, end). side -1 = left, +1 = right. end 1 = rear (push), -1 = front (brake)
SLOTS = [(-1, 1), (1, 1), (-1, -1), (1, -1)]
rooms = {}


def make_world(seed=None):
    rng = random.Random(seed if seed is not None else random.randrange(10 ** 9))
    real_seed = seed if seed is not None else rng.randrange(10 ** 9)
    rng = random.Random(real_seed)
    spikes = []
    step = 5.0
    i = -WORLD_HALF
    while i <= WORLD_HALF:
        spikes.append({"x": float(-WORLD_HALF), "y": float(i), "r": 1.25})
        spikes.append({"x": float(WORLD_HALF), "y": float(i), "r": 1.25})
        spikes.append({"x": float(i), "y": float(-WORLD_HALF), "r": 1.25})
        spikes.append({"x": float(i), "y": float(WORLD_HALF), "r": 1.25})
        i += step
    # middle spike clusters
    for _ in range(22):
        cx = rng.uniform(-WORLD_HALF + 18, WORLD_HALF - 18)
        cy = rng.uniform(-WORLD_HALF + 18, WORLD_HALF - 18)
        for _ in range(rng.randint(3, 7)):
            ang = rng.uniform(0, math.pi * 2)
            rr = rng.uniform(0, 7)
            spikes.append({"x": round(cx + math.cos(ang) * rr, 2),
                          "y": round(cy + math.sin(ang) * rr, 2),
                          "r": round(rng.uniform(0.9, 1.45), 2)})
    # coins
    coins = []
    attempts = 0
    while len(coins) < 55 and attempts < 3000:
        attempts += 1
        x = rng.uniform(-WORLD_HALF + 6, WORLD_HALF - 6)
        y = rng.uniform(-WORLD_HALF + 6, WORLD_HALF - 6)
        if any(math.hypot(x - s["x"], y - s["y"]) < s["r"] + 2.2 for s in spikes):
            continue
        if any(math.hypot(x - c["x"], y - c["y"]) < 5 for c in coins):
            continue
        coins.append({"x": round(x, 2), "y": round(y, 2)})
    return {"seed": real_seed, "half": WORLD_HALF, "spikes": spikes, "coins": coins}


class Room:
    def __init__(self, code, public, solo):
        self.code, self.public, self.solo = code, public, solo
        self.players = {}                    # token -> player dict
        self.world = make_world()
        self.state = "lobby"
        self.reset()

    def reset(self):
        self.x = self.y = self.a = self.vx = self.vy = self.w = 0.0
        self.time = 0.0
        self.score = 0
        self.collected = set()
        self.over = False

    def connected(self):
        return [p for p in self.players.values() if p["ws"]]

    def host(self):
        live = self.connected()
        return min(live, key=lambda p: p["slot"])["slot"] if live else -1

    def info(self):
        return {"type": "room", "code": self.code, "state": self.state, "solo": self.solo,
                "host": self.host(), "score": self.score,
                "players": [{"slot": p["slot"], "name": p["name"], "online": bool(p["ws"])}
                            for p in self.players.values()]}

    async def send_all(self, msg):
        data = json.dumps(msg)

        async def one(ws):
            try:
                await asyncio.wait_for(ws.send_text(data), 1)
            except Exception:
                pass

        await asyncio.gather(*(one(p["ws"]) for p in self.connected()))

    async def start(self):
        self.world = make_world()
        self.reset()
        self.state = "play"
        for p in self.players.values():
            p["stamina"], p["cool"], p["press"] = 100.0, 0.0, set()
        await self.send_all({"type": "world", "world": self.world, "collected": []})
        await self.send_all(self.info())

    def thrust(self, side, end):
        fwd = 3.6 if end == 1 else -2.4
        self.vx += math.sin(self.a) * fwd
        self.vy += math.cos(self.a) * fwd
        self.w += -side * end * 1.1

    def step(self):
        """One physics tick. Returns (bursts, new_coin_indices, game_over)."""
        self.time += TICK
        bursts = []
        new_coins = []
        for p in self.players.values():
            p["cool"] = max(0.0, p["cool"] - TICK)
            p["stamina"] = min(100.0, p["stamina"] + 20 * TICK)
            presses = p["press"]
            if presses and p["cool"] == 0 and p["stamina"] >= 15:
                if self.solo or len(self.players) == 1:
                    fired = [(s, 1) for s in presses]
                else:
                    fired = [SLOTS[p["slot"]]]
                for side, end in fired:
                    self.thrust(side, end)
                    bursts.append((p["slot"], side, end))
                p["stamina"] -= 15
                p["cool"] = 0.25
                p["press"] = set()
            elif p["cool"] == 0:
                p["press"] = set()

        drag = 0.972
        self.vx *= drag
        self.vy *= drag
        self.w *= 0.92
        self.x += self.vx * TICK
        self.y += self.vy * TICK
        self.a += self.w * TICK
        self.a *= 0.994

        half = self.world["half"]
        if abs(self.x) > half + 6 or abs(self.y) > half + 6:
            self.over = True
        # spike collision -> game over
        for s in self.world["spikes"]:
            if math.hypot(self.x - s["x"], self.y - s["y"]) < RADIUS + s["r"]:
                self.over = True
                break
        # coin collection
        for idx, c in enumerate(self.world["coins"]):
            if idx in self.collected:
                continue
            if math.hypot(self.x - c["x"], self.y - c["y"]) < 2.0:
                self.collected.add(idx)
                self.score += 10
                new_coins.append(idx)

        if self.over:
            self.state = "over"
        return bursts, new_coins, self.over

    def snapshot(self, bursts, new_coins):
        return {"type": "state", "x": round(self.x, 2), "y": round(self.y, 2),
                "a": round(self.a, 3), "time": round(self.time, 2), "score": self.score,
                "stamina": {p["slot"]: int(p["stamina"]) for p in self.players.values()},
                "bursts": bursts, "picked": new_coins}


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
                    await room.send_all(room.info())
                if room.state == "play" and room.connected():
                    bursts, new_coins, over = room.step()
                    await room.send_all(room.snapshot(bursts, new_coins))
                    if over:
                        await room.send_all({"type": "over", "time": round(room.time, 2),
                                             "score": room.score, "coins": len(room.collected)})
                        await room.send_all(room.info())
            except Exception as e:
                print("room error", code, e)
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
        return None, "Server full hai, thodi der baad try karo"
    code = "".join(random.choice("ABCDEFGHJKLMNPQRSTUVWXYZ23456789") for _ in range(5))
    room = rooms[code] = Room(code, public=mode != "solo" and mode != "create", solo=mode == "solo")
    # private rooms created via "create" are not public
    if mode == "create":
        room.public = False
    return room, None


@app.websocket("/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    room = player = None
    try:
        while True:
            raw = await ws.receive_text()
            if len(raw) > 20000:
                continue
            try:
                msg = json.loads(raw)
                kind = msg.get("type")
            except (ValueError, AttributeError):
                continue

            if kind == "ping":
                await ws.send_text('{"type":"pong"}')
            elif kind == "join" and not player:
                token = str(msg.get("token", ""))
                old = next(((r, r.players[token]) for r in rooms.values() if token in r.players), None)
                if msg.get("mode") == "rejoin":
                    if not old:
                        await ws.send_text(json.dumps({"type": "error", "text": "Room khatam ho gaya"}))
                        continue
                    room, player = old
                    player["ws"] = ws
                else:
                    target, err = pick_room(msg)
                    if not err and len(target.players) >= (1 if target.solo else MAX_PLAYERS):
                        err = "Room full hai"
                    if err:
                        await ws.send_text(json.dumps({"type": "error", "text": err}))
                        continue
                    room = target
                    token = secrets.token_hex(12)
                    used = {p["slot"] for p in room.players.values()}
                    slot = next(i for i in range(MAX_PLAYERS) if i not in used)
                    name = str(msg.get("name") or "Pig").strip()[:14] or "Pig"
                    player = room.players[token] = {"ws": ws, "slot": slot, "name": name, "left": 0,
                                                    "stamina": 100.0, "cool": 0.0, "press": set()}
                peers = [p["slot"] for p in room.connected() if p is not player]
                await ws.send_text(json.dumps({"type": "welcome", "token": token, "slot": player["slot"],
                                               "peers": peers, "ice": ice_servers()}))
                if room.state != "lobby":
                    await ws.send_text(json.dumps({"type": "world", "world": room.world,
                                                   "collected": sorted(room.collected)}))
                await room.send_all(room.info())
                if room.solo and room.state == "lobby":
                    await room.start()
            elif not player or player["ws"] is not ws:
                continue
            elif kind == "burst" and room.state == "play":
                side = msg.get("side")
                if side in (-1, 1):
                    player["press"].add(side)
            elif kind == "start" and room.state != "play" and player["slot"] == room.host():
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
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        if player and player["ws"] is ws:
            player["ws"] = None
            player["left"] = time.monotonic()
            await room.send_all(room.info())


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
