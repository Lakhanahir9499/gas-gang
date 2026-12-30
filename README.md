# Gas Gang

Co-op rafting browser game. 4 players control one raft. Fart to push.

## Local run

1. Install dependencies:
   pip install -r requirements.txt
2. Start server:
   python server.py
3. Open http://localhost:8000

## Render deploy

1. Push this repo to GitHub.
2. Create a new Web Service on Render.
3. Use render.yaml or set:
   - Build: pip install -r requirements.txt
   - Start: uvicorn server:app --host 0.0.0.0 --port $PORT
4. Set env vars (optional): TURN_URLS, TURN_USER, TURN_PASS.
5. Health check path: /health.

## Notes

- Rooms are in memory. Progress is stored in the browser.
- Voice uses WebRTC with STUN/TURN from env vars.
- Max 4 players per room.
