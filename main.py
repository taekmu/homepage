import asyncio
import time
import random
import msgspec
import httpx
import os
from collections import deque
from fastapi import FastAPI, WebSocket, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from fastapi.staticfiles import StaticFiles

# ================= 설정 구간 =================
FORCED_TICKERS = ["OG", "SHIB", "SOL", "ANIME", "SIGN", "EDGEX", "PEPE", "SAHARA", "FLOKI", "BARD", "AGI", "BFG" ]
VOL_SENSITIVITY = 1.0005 
# ============================================

class TickerInfo(msgspec.Struct):
    ticker: str
    price: float
    change_rate: float
    value_24h: float
    volume_24h: float
    volume_status: str
    probability: float      # 원본 유지
    predicted_change: float # 원본 유지
    signal: str             # 원본 유지
    rsi: float              # 원본 유지
    target_price: float     # [추가] 목표가
    stop_loss: float        # [추가] 손절가
    timestamp: int

app = FastAPI()

# [경로 해결] 절대 경로를 사용하여 templates 위치 고정
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
templates = Jinja2Templates(directory=os.path.join(BASE_DIR, "templates"))

# static 폴더 마운트 (폴더가 없어도 에러나지 않게 처리)
static_path = os.path.join(BASE_DIR, "static")
if os.path.exists(static_path):
    app.mount("/static", StaticFiles(directory=static_path), name="static")

client = httpx.AsyncClient(timeout=10)

class ConnectionManager:
    def __init__(self):
        self.active_connections: set[WebSocket] = set()
        self.cached_data: bytes = b""
        self.history_cache = {} 
        self.prev_volumes = {}

    async def connect(self, websocket: WebSocket):
        await websocket.accept()
        self.active_connections.add(websocket)
        if self.cached_data:
            await websocket.send_bytes(self.cached_data)

    def disconnect(self, websocket: WebSocket):
        self.active_connections.discard(websocket)

    async def broadcast(self, message: bytes):
        for ws in list(self.active_connections):
            try: await ws.send_bytes(message)
            except: self.disconnect(ws)

manager = ConnectionManager()

def calculate_rsi(prices):
    if len(prices) < 14: return 50.0
    deltas = [prices[i] - prices[i-1] for i in range(1, len(prices))]
    ups = sum([d for d in deltas if d > 0]) / 14
    downs = abs(sum([d for d in deltas if d < 0])) / 14
    return float(100 - (100 / (1 + (ups / downs))) if downs != 0 else 100.0)

def analyze_ticker(ticker, current_price, change_rate_24h):
    history = manager.history_cache.get(ticker, [])
    rsi_val = calculate_rsi(list(history))
    ma_val = sum(history) / len(history) if history else current_price
    disparity = (current_price / ma_val) * 100 if ma_val > 0 else 100
    
    prob = 50.0 + (rsi_val - 50) * 0.6 + (disparity - 100) * 1.5
    if change_rate_24h > 5: prob += 10
    final_prob = round(max(5.0, min(98.0, prob + random.uniform(-1, 1))), 1)
    final_pred = round((final_prob - 50) * 0.15 + random.uniform(-0.2, 0.2), 2)
    
    # [추가] 목표가 및 손절가 계산 로직
    target_margin = max(1.8, abs(final_pred) * 1.8) # 최소 1.8% 이상의 수익 구간 설정
    stop_margin = 1.5                             # 손절 기준 1.5% 설정
    
    target_price = round(current_price * (1 + target_margin / 100), 4)
    stop_loss = round(current_price * (1 - stop_margin / 100), 4)
    
    # 원본 시그널 로직 그대로 유지
    if final_prob >= 85: signal = "강력매수 🔥"
    elif final_prob >= 70: signal = "매수 👍"
    elif final_prob <= 25: signal = "강력매도 🚨"
    elif final_prob <= 40: signal = "매도 📉"
    else:
        if rsi_val <= 38: signal = "바닥 다지는 중 ⚓"
        elif rsi_val >= 62: signal = "고점 횡보 중 ⛰️"
        elif abs(change_rate_24h) < 0.5: signal = "힘 겨루기 중 ⏳"
        else: signal = "관망 및 대기 💤"
        
    return final_prob, final_pred, signal, round(rsi_val, 2), target_price, stop_loss

async def update_history_loop():
    while True:
        try:
            res = await client.get("https://api.bithumb.com/public/ticker/ALL_KRW")
            if res.status_code == 200:
                data = res.json()["data"]
                # 'date' 제외 필터링
                valid_keys = [k for k in data.keys() if k != 'date' and isinstance(data[k], dict)]
                top_tickers = sorted(valid_keys, key=lambda x: float(data[x]['acc_trade_value_24H']), reverse=True)[:15]
                target_tickers = set(top_tickers) | set(FORCED_TICKERS)
                for ticker in target_tickers:
                    try:
                        c_res = await client.get(f"https://api.bithumb.com/public/candlestick/{ticker}_KRW/10M")
                        if c_res.status_code == 200:
                            prices = [float(c[2]) for c in c_res.json()["data"][-20:]]
                            manager.history_cache[ticker] = deque(prices, maxlen=20)
                        await asyncio.sleep(0.05)
                    except: continue
        except: pass
        await asyncio.sleep(60)

async def data_loop():
    while True:
        try:
            res = await client.get("https://api.bithumb.com/public/ticker/ALL_KRW")
            if res.status_code != 200:
                await asyncio.sleep(1); continue
            raw = res.json()["data"]
            raw.pop("date", None)
            
            # 딕셔너리가 아닌 값 필터링 (USDT/KRW 무한생성 방지)
            actual_data = {k: v for k, v in raw.items() if isinstance(v, dict)}
            sorted_items = sorted(actual_data.items(), key=lambda x: float(x[1].get("acc_trade_value_24H", 0)), reverse=True)[:20]
            
            current_names = [item[0] for item in sorted_items]
            for ft in FORCED_TICKERS:
                if ft in actual_data and ft not in current_names:
                    sorted_items.append((ft, actual_data[ft]))
            
            data_list = []
            now_ts = int(time.time())
            for ticker, info in sorted_items:
                try:
                    price = float(info["closing_price"])
                    vol = float(info["units_traded_24H"])
                    status = "NORMAL"
                    if ticker in manager.prev_volumes and vol > manager.prev_volumes[ticker] * VOL_SENSITIVITY:
                        status = "SURGE"
                    manager.prev_volumes[ticker] = vol

                    prob, pred, signal, rsi_val, t_price, s_loss = analyze_ticker(ticker, price, float(info["fluctate_rate_24H"]))
                    data_list.append(TickerInfo(
                        ticker=ticker, price=price, change_rate=float(info["fluctate_rate_24H"]),
                        value_24h=float(info["acc_trade_value_24H"]), volume_24h=vol,
                        volume_status=status, probability=prob, predicted_change=pred,
                        signal=signal, rsi=rsi_val, target_price=t_price, stop_loss=s_loss,
                        timestamp=now_ts
                    ))
                except: continue
            
            if data_list:
                manager.cached_data = msgspec.json.encode(data_list)
                await manager.broadcast(manager.cached_data)
        except: pass
        await asyncio.sleep(1)

@app.on_event("startup")
async def startup():
    asyncio.create_task(update_history_loop())
    asyncio.create_task(data_loop())

@app.get("/", response_class=HTMLResponse)
async def home(request: Request):
    return templates.TemplateResponse("real2.html", {"request": request})

@app.websocket("/ws/stats")
async def websocket_endpoint(ws: WebSocket):
    await manager.connect(ws)
    try:
        while True: await ws.receive_text()
    except: pass
    finally: manager.disconnect(ws)

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
