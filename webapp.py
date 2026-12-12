"""Telegram Web App uchun API. Har so'rov Telegram initData imzosi bilan tekshiriladi."""
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qsl

from fastapi import APIRouter, BackgroundTasks, Depends, Header, HTTPException, Request
from pydantic import BaseModel


class Register(BaseModel):
    role: str
    profession: str = ""
    price: int = 0


class NewAdmin(BaseModel):
    who: str
    profession: str = ""
    price: int = 0


class NewSlots(BaseModel):
    date: str  # YYYY-MM-DD
    times: str  # "10:00 11:30"


def make_router(m) -> APIRouter:
    api = APIRouter(prefix="/api")

    def tg_user(x_init_data: str = Header(default="")) -> dict:
        data = dict(parse_qsl(x_init_data))
        given = data.pop("hash", "")
        check = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", m.BOT_TOKEN.encode(), hashlib.sha256).digest()
        good = hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(good.encode(), given.encode()) or time.time() - int(data.get("auth_date", 0)) > 86400:
            raise HTTPException(401, "Ilovani Telegram ichidan qayta oching.")
        return json.loads(data["user"])

    def need(role: str):
        def dep(u: dict = Depends(tg_user)) -> int:
            if m.get_role(u["id"]) != role:
                raise HTTPException(403, "Bu amal sizning rolingiz uchun emas.")
            return u["id"]
        return dep

    client, provider = need("client"), need("provider")

    def rows(items, *keys):
        return [{k: r[k] for k in keys} for r in items]

    def freed():
        with m.db() as c:
            return rows(c.execute(
                "SELECT s.id, s.start_at, s.price, p.profession, u.first_name AS provider_name FROM slots s "
                "JOIN providers p ON p.user_id = s.provider_id JOIN users u ON u.user_id = s.provider_id "
                "WHERE s.status = 'open' AND s.provider_id IN (SELECT user_id FROM approved) AND s.start_at >= ? AND EXISTS (SELECT 1 FROM cancellations x "
                "WHERE x.slot_id = s.id AND x.refilled_at IS NULL) ORDER BY s.start_at", (m.now_min(),)),
                "id", "start_at", "price", "profession", "provider_name")

    @api.get("/me")
    def me(u: dict = Depends(tg_user)):
        uid = u["id"]
        if not m.get_user(uid):
            m.register_user(uid, u.get("username"), u.get("first_name"))
        m.touch_activity(uid)
        has_phone = bool(m.get_phone(uid))
        out = {"name": u.get("first_name", ""), "has_phone": has_phone,
               "role": m.get_role(uid) if has_phone else None}
        role = out["role"]
        if role == "client":
            out["freed"] = freed()
            out["providers"] = rows(m.list_providers(), "user_id", "first_name", "profession", "price", "open_count")
            out["bookings"] = rows(m.get_client_bookings(uid), "id", "start_at", "price", "profession", "provider_name", "confirmed")
        elif role == "provider":
            out["approved"] = m.is_approved(uid)
            out["schedule"] = rows(m.get_provider_schedule(uid, 100), "id", "start_at", "price", "status",
                                   "client_name", "client_phone", "client_id", "confirmed")
            out["revenue"] = m.revenue_stats(uid)
            out["counts"] = m.provider_counts(uid)
        elif role == "admin":
            out["revenue"] = m.revenue_stats()
            out["freed"] = freed()
            out["bookings"] = rows(m.get_recent_bookings(), "id", "start_at", "price", "profession",
                                   "provider_name", "client_name", "client_phone")
            out["providers"] = rows(m.provider_overview(), "user_id", "approved", "first_name", "profession", "price",
                                    "booked_slots", "total_slots", "phone")
        return out

    @api.post("/register")
    def register(body: Register, u: dict = Depends(tg_user)):
        uid = u["id"]
        if not m.get_phone(uid) or m.get_role(uid):
            raise HTTPException(400, "Avval raqam yuboring yoki siz allaqachon ro'yxatdasiz.")
        if body.role == "client":
            m.set_role(uid, "client")
        elif body.role == "provider" and 2 <= len(body.profession.strip()) <= 40 and 1000 <= body.price <= 100_000_000:
            m.save_provider(uid, body.profession.strip(), body.price)
        else:
            raise HTTPException(400, "Kasb (2–40 belgi) va narxni (kamida 1 000) to'g'ri kiriting.")
        return {"ok": True}

    @api.post("/admins")
    async def add_admin(body: NewAdmin, request: Request, uid: int = Depends(need("admin"))):
        pid = await m.run(m.find_user, body.who)
        if not pid or not await m.run(m.get_phone, pid):
            raise HTTPException(404, "Topilmadi. U avval botga /start yozib, raqamini yuborsin.")
        if await m.run(m.is_admin_user, pid):
            raise HTTPException(400, "Bu super admin.")
        if not await m.run(m.get_provider, pid):
            job = body.profession.strip()
            if not 2 <= len(job) <= 40 or not 1000 <= body.price <= 100_000_000:
                raise HTTPException(400, "Yangi kasb egasi uchun kasb va narxni kiriting.")
            if await m.run(m.get_client_bookings, pid):
                raise HTTPException(409, "Unda faol mijoz bronlari bor. Avval ularni bekor qilsin.")
            await m.run(m.save_provider, pid, job, body.price)
        return await grant(pid, True, request, uid)

    @api.post("/bookings/{sid}/{action}")
    async def decide(sid: int, action: str, client_id: int, request: Request, uid: int = Depends(provider)):
        if action not in ("accept", "reject") or not m.is_approved(uid):
            raise HTTPException(403, "Ruxsat yo'q.")
        if not await m.decide(request.app.state.bot, uid, sid, client_id, action == "accept"):
            raise HTTPException(409, "Bu bron o'zgargan yoki allaqachon javob berilgan.")
        return {"ok": True}

    @api.post("/providers/{pid}/admin")
    async def grant(pid: int, on: bool, request: Request, uid: int = Depends(need("admin"))):
        if not await m.run(m.get_provider, pid):
            raise HTTPException(404, "Mutaxassis topilmadi.")
        await m.run(m.set_approved, pid, on)
        text = ("✅ Sizga servis adminligi berildi. Endi vaqt qo'shing, buyurtmalar sizga keladi."
                if on else "⛔ Servis adminligingiz olib qo'yildi.")
        await m.safe_send(request.app.state.bot, pid, text)
        return {"ok": True}

    @api.get("/providers/{pid}")
    def provider_page(pid: int, uid: int = Depends(client)):
        return {"slots": rows(m.get_open_slots(pid, 60), "id", "start_at", "price"),
                "subscribed": m.is_subscribed(uid, pid)}

    @api.post("/providers/{pid}/subscribe")
    def subscribe(pid: int, uid: int = Depends(client)):
        if not m.get_provider(pid):
            raise HTTPException(404, "Mutaxassis topilmadi.")
        return {"subscribed": m.toggle_subscription(uid, pid)}

    @api.post("/slots/{sid}/book")
    async def book(sid: int, request: Request, uid: int = Depends(client)):
        res = await m.do_book(request.app.state.bot, uid, sid)
        if not res["ok"]:
            raise HTTPException(409, m.REASONS[res["reason"]])
        return res

    @api.post("/slots/{sid}/cancel")
    def cancel(sid: int, request: Request, tasks: BackgroundTasks, uid: int = Depends(client)):
        if not m.cancel_booking(sid, uid):
            raise HTTPException(409, "Bronni bekor qilib bo'lmadi.")
        tasks.add_task(m.notify_cancel, request.app.state.bot, sid, uid)
        return {"ok": True}

    @api.post("/slots")
    def add_slots(body: NewSlots, uid: int = Depends(provider)):
        y, _, md = body.date.partition("-")
        month, _, day = md.partition("-")
        if not m.is_approved(uid):
            raise HTTPException(403, m.PENDING)
        starts, errors = m.parse_slots(f"{day}.{month}.{y} " + " ".join(body.times.split()))
        if not starts:
            raise HTTPException(400, "; ".join(errors) or "Sana va vaqtni kiriting.")
        added, skipped = m.create_slots(uid, m.get_provider(uid)["price"], starts)
        return {"added": added, "skipped": skipped, "errors": errors}

    @api.delete("/slots/{sid}")
    async def remove(sid: int, request: Request, uid: int = Depends(provider)):
        slot = await m.run(m.get_slot, sid)
        if not slot or not await m.run(m.delete_open_slot, sid, uid):
            raise HTTPException(409, "Bu vaqtni o'chirib bo'lmadi.")
        await m.close_offers(request.app.state.bot, sid, None, f"⛔ Bu vaqt ({m.fmt_slot(slot['start_at'])}) bekor qilindi.")
        return {"ok": True}

    return api
