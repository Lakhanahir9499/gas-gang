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
HALF_W = 9.0          # half river width
RADIUS = 1.4          # raft collision radius
MAX_PLAYERS = 4
MAX_ROOMS = 40
REJOIN_SECS = 30
# slot: (side, end). side -1 = left, +1 = right. end 1 = rear, -1 = front (brake)
SLOTS = [(-1, 1), (1, 1), (-1, -1), (1, -1)]
rooms = {}


def make_level(n):
    rng = random.Random(1000 + n)
    length = 120 + n * 60
    obstacles, pools = [], []
    gap = 0.0
    y = 18.0
    while y < length - 12:
        gap = max(-5.0, min(5.0, gap + rng.uniform(-3.5, 3.5)))
        width = 8.0 - n                      # clear lane gets narrower each level
        for _ in range(1 + n):
            x = rng.uniform(-HALF_W + 1, HALF_W - 1)
            r = rng.uniform(0.7, 1.3)
            oy = y + rng.uniform(-2, 2)
            if HALF_W - abs(x) - r < 3.0:        # no narrow slot against the bank
                x = math.copysign(HALF_W - r, x)
            crowded = any(math.hypot(x - o["x"], oy - o["y"]) < r + o["r"] + 3.1 for o in obstacles)
            if abs(x - gap) > width / 2 + r and not crowded:  # raft must fit between any two
                obstacles.append({"x": round(x, 2), "y": round(oy, 2),
                                  "r": round(r, 2), "t": rng.choice(["rock", "rock", "log"])})
        if n > 1 and rng.random() < 0.18:
            pools.append({"x": round(rng.uniform(-5, 5), 2), "y": round(y + 5, 2), "r": 3.0})
        y += 10 - n
    return {"n": n, "length": length, "half": HALF_W, "obstacles": obstacles, "pools": pools}


class Room:
    def __init__(self, code, public, solo):
        self.code, self.public, self.solo = code, public, solo
        self.players = {}                    # token -> player dict
        self.level = make_level(1)
        self.state = "lobby"
        self.reset()

    def reset(self):
        self.x = self.y = self.a = self.vx = self.vy = self.w = 0.0
        self.time = 0.0
        self.bumps = 0

    def connected(self):
        return [p for p in self.players.values() if p["ws"]]

    def host(self):
        live = self.connected()
        return min(live, key=lambda p: p["slot"])["slot"] if live else -1

    def info(self):
        return {"type": "room", "code": self.code, "state": self.state, "solo": self.solo,
                "level": self.level["n"], "host": self.host(),
                "players": [{"slot": p["slot"], "name": p["name"], "online": bool(p["ws"])}
                            for p in self.players.values()]}

    async def send_all(self, msg):
        data = json.dumps(msg)

        async def one(ws):
            try:
                await asyncio.wait_for(ws.send_text(data), 1)
            except Exception:
                pass                         # the receive loop handles the disconnect

        await asyncio.gather(*(one(p["ws"]) for p in self.connected()))

    async def start(self, n):
        self.level = make_level(n)
        self.reset()
        self.state = "play"
        for p in self.players.values():
            p["stamina"], p["cool"], p["press"] = 100.0, 0.0, set()
        await self.send_all({"type": "level", "level": self.level})
        await self.send_all(self.info())

    def thrust(self, side, end):
        fwd = 3.6 if end == 1 else -2.4
        self.vx += math.sin(self.a) * fwd
        self.vy += math.cos(self.a) * fwd
        # rear-left pushes the nose right, front-left brakes and turns left
        self.w += -side * end * 1.1

    def step(self):
        """One physics tick. Returns the list of (slot, side, end) bursts fired."""
        self.time += TICK
        bursts = []
        for p in self.players.values():
            p["cool"] = max(0.0, p["cool"] - TICK)
            p["stamina"] = min(100.0, p["stamina"] + 18 * TICK)
            presses = p["press"]
            if presses and p["cool"] == 0 and p["stamina"] >= 20:
                if self.solo or len(self.players) == 1:
                    # solo: press = -1 fires the left frog, +1 the right frog
                    fired = [(s, 1) for s in presses]
                else:
                    fired = [SLOTS[p["slot"]]]
                for side, end in fired:
                    self.thrust(side, end)
                    bursts.append((p["slot"], side, end))
                p["stamina"] -= 20
                p["cool"] = 0.35
                p["press"] = set()
            elif p["cool"] == 0:
                p["press"] = set()

        self.vy += 1.1 * TICK                # river current
        for pool in self.level["pools"]:
            dx, dy = pool["x"] - self.x, pool["y"] - self.y
            d = math.hypot(dx, dy)
            if 0.1 < d < pool["r"]:
                self.vx += dx / d * 3 * TICK
                self.vy += dy / d * 3 * TICK
                self.w += 2.5 * TICK

        drag = 0.975
        self.vx *= drag
        self.vy *= drag
        self.w *= 0.93
        self.x += self.vx * TICK
        self.y += self.vy * TICK
        self.a += self.w * TICK
        self.a *= 0.995                      # current slowly straightens the raft

        limit = self.level["half"] - RADIUS
        if abs(self.x) > limit:
            self.x = math.copysign(limit, self.x)
            self.vx *= -0.5
        if self.y < -4:
            self.y, self.vy = -4, abs(self.vy) * 0.5

        for o in self.level["obstacles"]:
            dx, dy = self.x - o["x"], self.y - o["y"]
            d = math.hypot(dx, dy)
            need = RADIUS + o["r"]
            if d < need:
                nx, ny = (dx / d, dy / d) if d > 0.001 else (0.0, -1.0)
                self.x, self.y = o["x"] + nx * need, o["y"] + ny * need
                into = self.vx * nx + self.vy * ny
                if into < 0:
                    self.vx -= 1.5 * into * nx
                    self.vy -= 1.5 * into * ny
                    if into < -1.5:
                        self.bumps += 1
                        self.w += nx * 0.8

        if self.y >= self.level["length"]:
            self.state = "done"
        return bursts

    def snapshot(self, bursts):
        return {"type": "state", "x": round(self.x, 2), "y": round(self.y, 2),
                "a": round(self.a, 3), "time": round(self.time, 2), "bumps": self.bumps,
                "stamina": {p["slot"]: int(p["stamina"]) for p in self.players.values()},
                "bursts": bursts}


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
                    bursts = room.step()
                    await room.send_all(room.snapshot(bursts))
                    if room.state == "done":
                        await room.send_all({"type": "done", "time": round(room.time, 2),
                                             "level": room.level["n"], "bumps": room.bumps})
                        await room.send_all(room.info())
            except Exception as e:           # one bad room must not stop the rest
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
    """Find or create a room for a join request. Returns (room, error)."""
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
    room = rooms[code] = Room(code, public=mode == "quick", solo=mode == "solo")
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
                    name = str(msg.get("name") or "Frog").strip()[:14] or "Frog"
                    player = room.players[token] = {"ws": ws, "slot": slot, "name": name, "left": 0,
                                                    "stamina": 100.0, "cool": 0.0, "press": set()}
                peers = [p["slot"] for p in room.connected() if p is not player]
                await ws.send_text(json.dumps({"type": "welcome", "token": token, "slot": player["slot"],
                                               "peers": peers, "ice": ice_servers()}))
                if room.state != "lobby":
                    await ws.send_text(json.dumps({"type": "level", "level": room.level}))
                await room.send_all(room.info())
                if room.solo and room.state == "lobby":
                    await room.start(1)
            elif not player or player["ws"] is not ws:
                continue
            elif kind == "burst" and room.state == "play":
                side = msg.get("side")
                if side in (-1, 1):
                    player["press"].add(side)
            elif kind == "start" and room.state != "play" and player["slot"] == room.host():
                n = msg.get("level")
                if n in (1, 2, 3):
                    await room.start(n)
            elif kind == "signal":
                # WebRTC signalling, only between players of the same room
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
