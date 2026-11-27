"""
HelpHub marketplace routes  (added to the Flask app by app.py)

The workflow
    1. A user posts a request (FREE community help or PAID professional service).
    2. Eligible helpers press "Accept Request". This only SHOWS INTEREST (an "offer").
       It does not assign the helper and it does not mean the user agreed to pay anything.
    3. Paid service: the interested helper proposes a price in INR (optional labour / material breakdown + note).
    4. The user compares helpers and chooses:
         free  -> "Choose this helper"
         paid  -> "Accept Price"   or   "Reject & Find Another Helper"
       Only now the request is CONFIRMED: the helper is assigned, contact details and (if the helper chooses
       to share it) live location are unlocked, and the agreed price is saved.
    5. After confirmation the helper cannot change the price. A change needs a "price revision" that the
       user must approve.
    6. Chat is available between the user and each interested helper (and with the confirmed helper until the
       request is completed or cancelled). Access is checked on the server for every message.

Payments happen directly between the people (cash / UPI) OUTSIDE HelpHub. HelpHub never verifies a payment;
it only stores what each person REPORTS.
"""

import threading
import time

from flask import g, jsonify, request

MAX_PRICE_INR = 1_000_000
MAX_NOTE = 500
MAX_MESSAGE = 1000
ACTIVE_OFFER = ("interested", "price_proposed")
REPORT_REASONS = {
    "harassment": "Harassment or inappropriate conduct",
    "pressure": "Pressure to pay, or unsafe behaviour",
    "fraud": "Fraud or fake identity",
    "other": "Something else",
}
CHAT_CALLS = {}
CHAT_LOCK = threading.Lock()
MAX_MESSAGES_PER_MINUTE = 30


def register(app, d):
    """d = the helper functions and settings that app.py hands over."""
    ApiError = d.ApiError

    # ------------------------------------------------------------------ small helpers
    def whole_rupees(value, label, low=1, high=None, required=True):
        high = high or MAX_PRICE_INR
        if value in (None, ""):
            if required:
                raise ApiError(400, "invalid_price", f"{label} is required.")
            return None
        if isinstance(value, bool) or (isinstance(value, float) and value != int(value)):
            raise ApiError(400, "invalid_price", f"{label} must be a whole number of rupees.")
        try:
            number = int(value)
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_price", f"{label} must be a whole number of rupees.")
        if number < low or number > high:
            raise ApiError(400, "invalid_price", f"{label} must be between {low} and {high:,} rupees.")
        return number


    def load_request(conn, request_id):
        row = conn.execute(f"SELECT {d.REQ_COLS} FROM requests WHERE id = ?", (request_id,)).fetchone()
        if row is None:
            raise ApiError(404, "not_found", "Request not found")
        return row

    def requester_request(conn, request_id):
        """The request, but only for the requester who owns it (everyone else gets 404)."""
        row = load_request(conn, request_id)
        if row["user_id"] != g.user["id"]:
            raise ApiError(404, "not_found", "Request not found")
        return row

    def code_of(request_id):
        return "HH-" + str(1000 + request_id)

    def helper_summary(conn, helper_id):
        """Real, stored numbers only: average rating, number of reviews, completed jobs, service categories."""
        user = conn.execute("SELECT full_name, services, avatar FROM users WHERE id = ?", (helper_id,)).fetchone()
        done = conn.execute("SELECT COUNT(*) AS n FROM requests WHERE helper_id = ? AND status = 'Completed'", (helper_id,)).fetchone()
        return {"name": user["full_name"] if user else "Helper", "hasPhoto": bool(user and user["avatar"]),
                "services": d.services_from(user["services"] if user else ""),
                "rating": d.helper_rating_stats(conn, helper_id), "completedCount": int(done["n"])}

    def unread_in_thread(conn, request_id, helper_id, viewer_id):
        row = conn.execute("SELECT COUNT(*) AS n FROM messages WHERE request_id = ? AND helper_id = ? AND sender_id <> ? AND read_at IS NULL",
                           (request_id, helper_id, viewer_id)).fetchone()
        return int(row["n"])

    def offer_json(conn, o, viewer_id):
        info = helper_summary(conn, o["helper_id"])
        return {"id": o["id"], "helperId": o["helper_id"], "name": info["name"], "hasPhoto": info["hasPhoto"], "services": info["services"],
                "status": o["status"], "priceInr": o["price_inr"], "labourInr": o["labour_inr"], "materialInr": o["material_inr"],
                "note": o["price_note"], "vehicle": o["vehicle"], "distanceKm": o["distance_km"], "etaMinutes": o["eta_minutes"],
                "rating": info["rating"], "completedCount": info["completedCount"],
                "unread": unread_in_thread(conn, o["request_id"], o["helper_id"], viewer_id),
                "createdAt": o["created_at"], "updatedAt": o["updated_at"]}

    def price_guide(conn, category, city):
        """An indicative range ONLY if someone stored a real one in price_guides. Otherwise None (nothing is invented)."""
        row = conn.execute(
            "SELECT min_inr, max_inr, source, city, updated_at FROM price_guides WHERE category = ? AND (city = ? OR city IS NULL) "
            "ORDER BY CASE WHEN city IS NULL THEN 1 ELSE 0 END, id DESC LIMIT 1", (category, city or "")).fetchone()
        if not row:
            return None
        return {"minInr": row["min_inr"], "maxInr": row["max_inr"], "source": row["source"], "area": row["city"] or "all areas",
                "updatedAt": row["updated_at"],
                "disclaimer": "Indicative estimate only, not a guaranteed market rate. Helpers set their own prices and you decide whether to accept."}

    # ------------------------------------------------------------------ OFFERS (helper side)
    @app.route("/api/requests/<int:request_id>/offers", methods=["POST"])
    @d.login_required("helper")
    def create_offer(request_id):
        """'Accept Request' = show interest. This does NOT assign the helper and is NOT an agreement to any price."""
        data = request.get_json(silent=True) or {}
        try:
            lat = d.read_coordinate(data.get("latitude"), -90, 90, "latitude")
            lng = d.read_coordinate(data.get("longitude"), -180, 180, "longitude")
        except ValueError as error:
            raise ApiError(400, "invalid_coordinates", str(error))
        if lat is None or lng is None:
            lat = lng = None
        vehicle = str(data.get("vehicle") or "").strip()[:80]
        uid = g.user["id"]
        conn = d.get_db()
        try:
            row = load_request(conn, request_id)
            if row["user_id"] is None:
                raise ApiError(404, "not_found", "Request not found")
            if row["status"] != d.STATUSES[0]:
                raise ApiError(409, "not_open", "This request is no longer open.")
            if conn.execute("SELECT request_id FROM request_declines WHERE request_id = ? AND helper_id = ?", (request_id, uid)).fetchone():
                raise ApiError(409, "declined", "You declined this request.")
            me = conn.execute("SELECT services FROM users WHERE id = ?", (uid,)).fetchone()
            if not d.helper_serves(me["services"], row["problem"]):
                raise ApiError(403, "not_eligible", "This request is outside the service categories on your profile.")
            distance = eta = None
            if lat is not None and row["latitude"] is not None:
                distance = round(d.haversine_km(lat, lng, row["latitude"], row["longitude"]), 1)
                if distance > d.OFFER_RADIUS_KM:
                    raise ApiError(403, "too_far", f"This request is about {distance} km away, outside the {int(d.OFFER_RADIUS_KM)} km area.")
                route = d.route_eta(lat, lng, row["latitude"], row["longitude"])
                eta = route["minutes"] if route else None
            stamp = d.now_iso()
            try:
                offer_id = conn.execute(
                    "INSERT INTO offers (request_id, helper_id, status, vehicle, distance_km, eta_minutes, created_at, updated_at) "
                    "VALUES (?, ?, 'interested', ?, ?, ?, ?, ?) RETURNING id", (request_id, uid, vehicle, distance, eta, stamp, stamp)).fetchone()["id"]
            except d.INTEGRITY_ERRORS:
                conn.rollback()
                raise ApiError(409, "already_offered", "You have already shown interest in this request.")
            d.notify(conn, row["user_id"], "helper_interested", request_id, f"{g.user['full_name']} is interested in {code_of(request_id)}",
                     "Open the request to compare helpers." + (" They will propose a price." if row["service_type"] == "paid" else ""))
            conn.commit()
            offer = conn.execute("SELECT * FROM offers WHERE id = ?", (offer_id,)).fetchone()
            return jsonify(offer_json(conn, offer, uid)), 201
        finally:
            conn.close()

    @app.route("/api/offers/mine", methods=["GET"])
    @d.login_required("helper")
    def my_offers():
        """The helper's own offers (interested / price proposed, plus a few recently closed ones). No phone, no GPS."""
        uid = g.user["id"]
        conn = d.get_db()
        try:
            rows = conn.execute(
                "SELECT o.*, r.problem, r.description, r.location, r.urgency, r.service_type, r.status AS request_status, "
                "r.name AS requester_name, r.user_id AS requester_id, r.created_at AS request_created, r.city AS request_city "
                "FROM offers o JOIN requests r ON r.id = o.request_id "
                "WHERE o.helper_id = ? AND o.status <> 'accepted' ORDER BY o.updated_at DESC LIMIT 30", (uid,)).fetchall()
            out = []
            for o in rows:
                item = {"id": o["id"], "requestId": o["request_id"], "requestCode": code_of(o["request_id"]), "status": o["status"],
                        "problem": o["problem"], "description": o["description"], "location": o["location"], "urgency": o["urgency"],
                        "serviceType": o["service_type"] or "free", "requestStatus": o["request_status"], "requesterName": o["requester_name"],
                        "priceInr": o["price_inr"], "labourInr": o["labour_inr"], "materialInr": o["material_inr"], "note": o["price_note"],
                        "distanceKm": o["distance_km"], "etaMinutes": o["eta_minutes"], "createdAt": o["created_at"], "updatedAt": o["updated_at"],
                        "unread": unread_in_thread(conn, o["request_id"], uid, uid)}
                if o["status"] in ACTIVE_OFFER:
                    guide = price_guide(conn, o["problem"], o["request_city"]) if o["service_type"] == "paid" else None
                    item["priceGuide"] = guide
                out.append(item)
        finally:
            conn.close()
        return jsonify(out)

    @app.route("/api/requests/<int:request_id>/offers/<int:offer_id>/price", methods=["PUT"])
    @d.login_required("helper")
    def propose_price(request_id, offer_id):
        """A PAID request only: the interested helper proposes a price. The user must still approve it."""
        data = request.get_json(silent=True) or {}
        price = whole_rupees(data.get("priceInr"), "Price")
        labour = whole_rupees(data.get("labourInr"), "Labour charge", low=0, required=False)
        material = whole_rupees(data.get("materialInr"), "Material cost", low=0, required=False)
        if labour is not None or material is not None:
            labour, material = labour or 0, material or 0
            if labour + material != price:
                raise ApiError(400, "invalid_breakdown", "Labour + material cost must add up to the total price.")
        note = str(data.get("note") or "").strip()[:MAX_NOTE]
        conn = d.get_db()
        try:
            row = load_request(conn, request_id)
            offer = conn.execute("SELECT * FROM offers WHERE id = ? AND request_id = ?", (offer_id, request_id)).fetchone()
            if offer is None or offer["helper_id"] != g.user["id"]:
                raise ApiError(404, "not_found", "Offer not found")
            if (row["service_type"] or "free") != "paid":
                raise ApiError(409, "free_request", "This is free community help, so there is no price.")
            if row["status"] != d.STATUSES[0] or offer["status"] not in ACTIVE_OFFER:
                raise ApiError(409, "closed", "This request or offer is closed, so the price can't be changed.")
            conn.execute("UPDATE offers SET status = 'price_proposed', price_inr = ?, labour_inr = ?, material_inr = ?, price_note = ?, updated_at = ? WHERE id = ?",
                         (price, labour, material, note, d.now_iso(), offer_id))
            d.notify(conn, row["user_id"], "price_proposed", request_id, f"{g.user['full_name']} proposed \u20b9{price:,} for {code_of(request_id)}",
                     "Review the price. Nothing is confirmed until you accept it.")
            conn.commit()
            return jsonify(offer_json(conn, conn.execute("SELECT * FROM offers WHERE id = ?", (offer_id,)).fetchone(), g.user["id"]))
        finally:
            conn.close()

    # ------------------------------------------------------------------ OFFERS (requester side)
    @app.route("/api/requests/<int:request_id>/offers", methods=["GET"])
    @d.login_required("user")
    def list_offers(request_id):
        """The requester compares the helpers who showed interest (cheapest proposal first)."""
        conn = d.get_db()
        try:
            row = requester_request(conn, request_id)
            offers = conn.execute("SELECT * FROM offers WHERE request_id = ? AND status IN ('interested', 'price_proposed', 'accepted')", (request_id,)).fetchall()
            items = [offer_json(conn, o, g.user["id"]) for o in offers]
            items.sort(key=lambda o: (o["priceInr"] is None, o["priceInr"] or 0, o["id"]))
            guide = price_guide(conn, row["problem"], row["city"]) if (row["service_type"] or "free") == "paid" else None
            return jsonify({"serviceType": row["service_type"] or "free", "requestStatus": row["status"], "offers": items, "priceGuide": guide})
        finally:
            conn.close()

    def confirm_offer(conn, row, offer, agreed_price):
        """The request becomes CONFIRMED: this helper is assigned, the price (if any) is saved, other offers are closed."""
        helper = conn.execute("SELECT full_name, phone_number FROM users WHERE id = ?", (offer["helper_id"],)).fetchone()
        stamp = d.now_iso()
        done = conn.execute(
            "UPDATE requests SET status = ?, helper_id = ?, helper_name = ?, helper_phone = ?, helper_vehicle = ?, accepted_at = ?, "
            "agreed_price_inr = ?, price_agreed_at = ? WHERE id = ? AND status = ?",
            (d.STATUSES[1], offer["helper_id"], helper["full_name"], helper["phone_number"], offer["vehicle"] or "", stamp,
             agreed_price, stamp if agreed_price else None, row["id"], d.STATUSES[0]))
        if done.rowcount == 0:
            raise ApiError(409, "not_open", "This request is no longer open.")
        conn.execute("UPDATE offers SET status = 'accepted', updated_at = ? WHERE id = ?", (stamp, offer["id"]))
        others = conn.execute("SELECT id, helper_id FROM offers WHERE request_id = ? AND id <> ? AND status IN ('interested', 'price_proposed')", (row["id"], offer["id"])).fetchall()
        conn.execute("UPDATE offers SET status = 'not_selected', updated_at = ? WHERE request_id = ? AND id <> ? AND status IN ('interested', 'price_proposed')", (stamp, row["id"], offer["id"]))
        code = code_of(row["id"])
        d.notify(conn, offer["helper_id"], "confirmed", row["id"], f"You were chosen for {code}",
                 (f"Agreed price \u20b9{agreed_price:,}. " if agreed_price else "") + "Contact details are now available.")
        for other in others:
            d.notify(conn, other["helper_id"], "not_selected", row["id"], f"{code}: the requester chose another helper", "")

    def offer_for(conn, request_id, offer_id):
        offer = conn.execute("SELECT * FROM offers WHERE id = ? AND request_id = ?", (offer_id, request_id)).fetchone()
        if offer is None:
            raise ApiError(404, "not_found", "Offer not found")
        return offer

    @app.route("/api/requests/<int:request_id>/offers/<int:offer_id>/choose", methods=["POST"])
    @d.login_required("user")
    def choose_offer(request_id, offer_id):
        """FREE help only: the requester picks one of the interested helpers."""
        conn = d.get_db()
        try:
            row = requester_request(conn, request_id)
            offer = offer_for(conn, request_id, offer_id)
            if (row["service_type"] or "free") != "free":
                raise ApiError(409, "paid_request", "This is a paid request. Use Accept Price on a helper's proposed price.")
            if row["status"] != d.STATUSES[0] or offer["status"] != "interested":
                raise ApiError(409, "closed", "This helper can't be chosen any more.")
            confirm_offer(conn, row, offer, None)
            conn.commit()
            return jsonify(d.public_dict(load_request(conn, request_id)))
        finally:
            conn.close()

    @app.route("/api/requests/<int:request_id>/offers/<int:offer_id>/accept-price", methods=["POST"])
    @d.login_required("user")
    def accept_price(request_id, offer_id):
        """PAID help: the requester approves exactly the amount they saw. Only now is the service confirmed."""
        data = request.get_json(silent=True) or {}
        seen = data.get("priceInr")
        conn = d.get_db()
        try:
            row = requester_request(conn, request_id)
            offer = offer_for(conn, request_id, offer_id)
            if (row["service_type"] or "free") != "paid":
                raise ApiError(409, "free_request", "This is free community help, so there is no price to accept.")
            if row["status"] != d.STATUSES[0] or offer["status"] != "price_proposed" or not offer["price_inr"]:
                raise ApiError(409, "no_price", "There is no open price proposal from this helper.")
            if seen != offer["price_inr"]:           # the helper changed it after you looked: you must look again
                raise ApiError(409, "price_changed", "The proposed price has changed. Please review the new price before accepting.")
            confirm_offer(conn, row, offer, offer["price_inr"])
            conn.commit()
            return jsonify(d.public_dict(load_request(conn, request_id)))
        finally:
            conn.close()

    @app.route("/api/requests/<int:request_id>/offers/<int:offer_id>/reject", methods=["POST"])
    @d.login_required("user")
    def reject_offer(request_id, offer_id):
        """'Reject & Find Another Helper': that arrangement is closed (no penalty); the request stays open for others."""
        conn = d.get_db()
        try:
            row = requester_request(conn, request_id)
            offer = offer_for(conn, request_id, offer_id)
            if row["status"] != d.STATUSES[0] or offer["status"] not in ACTIVE_OFFER:
                raise ApiError(409, "closed", "This offer is already closed.")
            conn.execute("UPDATE offers SET status = 'rejected', updated_at = ? WHERE id = ?", (d.now_iso(), offer_id))
            d.notify(conn, offer["helper_id"], "rejected", request_id,
                     f"{code_of(request_id)}: the requester did not accept" + (" your price" if offer["status"] == "price_proposed" else " your offer"), "")
            conn.commit()
            return jsonify({"message": "Offer closed. You can choose another helper."})
        finally:
            conn.close()

    # ------------------------------------------------------------------ PRICE REVISIONS (after confirmation)
    @app.route("/api/requests/<int:request_id>/price-revision", methods=["POST"])
    @d.login_required("helper")
    def request_revision(request_id):
        """The agreed price is locked. If extra work or material is needed the helper must ASK, and the user must approve."""
        data = request.get_json(silent=True) or {}
        new_price = whole_rupees(data.get("newPriceInr"), "New price")
        reason = str(data.get("reason") or "").strip()[:MAX_NOTE]
        if len(reason) < 10:
            raise ApiError(400, "reason_required", "Please explain the extra work or material (at least 10 characters).")
        conn = d.get_db()
        try:
            row = load_request(conn, request_id)
            if row["helper_id"] != g.user["id"]:
                raise ApiError(404, "not_found", "Request not found")
            if (row["service_type"] or "free") != "paid" or not row["agreed_price_inr"]:
                raise ApiError(409, "no_agreed_price", "There is no agreed price to revise.")
            if row["status"] not in d.ACCEPTED_STATUSES:
                raise ApiError(409, "finished", "This request has ended.")
            if new_price == row["agreed_price_inr"]:
                raise ApiError(400, "same_price", "The new price is the same as the agreed price.")
            if conn.execute("SELECT id FROM price_revisions WHERE request_id = ? AND status = 'pending'", (request_id,)).fetchone():
                raise ApiError(409, "pending_exists", "A price change is already waiting for the requester's approval.")
            conn.execute("INSERT INTO price_revisions (request_id, helper_id, old_price_inr, new_price_inr, reason, status, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                         (request_id, g.user["id"], row["agreed_price_inr"], new_price, reason, d.now_iso()))
            d.notify(conn, row["user_id"], "price_revision", request_id,
                     f"{code_of(request_id)}: price change requested \u20b9{row['agreed_price_inr']:,} \u2192 \u20b9{new_price:,}", reason[:200])
            conn.commit()
            return jsonify({"message": "Sent. The agreed price stays the same until the requester approves."}), 201
        finally:
            conn.close()

    @app.route("/api/requests/<int:request_id>/price-revision/<int:revision_id>", methods=["PUT"])
    @d.login_required("user")
    def decide_revision(request_id, revision_id):
        decision = str((request.get_json(silent=True) or {}).get("decision") or "").strip()
        if decision not in ("approve", "reject"):
            raise ApiError(400, "invalid_decision", "decision must be 'approve' or 'reject'.")
        conn = d.get_db()
        try:
            row = requester_request(conn, request_id)
            rev = conn.execute("SELECT * FROM price_revisions WHERE id = ? AND request_id = ?", (revision_id, request_id)).fetchone()
            if rev is None:
                raise ApiError(404, "not_found", "Price change not found")
            if rev["status"] != "pending" or row["status"] in d.FINISHED:
                raise ApiError(409, "closed", "This price change is already decided or the request has ended.")
            stamp = d.now_iso()
            conn.execute("UPDATE price_revisions SET status = ?, decided_at = ? WHERE id = ?", ("approved" if decision == "approve" else "rejected", stamp, revision_id))
            if decision == "approve":
                conn.execute("UPDATE requests SET agreed_price_inr = ?, price_agreed_at = ? WHERE id = ?", (rev["new_price_inr"], stamp, request_id))
            d.notify(conn, rev["helper_id"], "revision_" + decision, request_id,
                     f"{code_of(request_id)}: price change " + ("approved" if decision == "approve" else "rejected"),
                     f"Agreed price is \u20b9{(rev['new_price_inr'] if decision == 'approve' else rev['old_price_inr']):,}.")
            conn.commit()
            return jsonify(d.public_dict(load_request(conn, request_id)))
        finally:
            conn.close()

    # ------------------------------------------------------------------ CHAT
    def chat_thread(conn, request_id, helper_param):
        """(request, helper_id of the thread, offer). Only the requester or that thread's helper gets in; others get 404."""
        row = conn.execute("SELECT id, user_id, helper_id, status, service_type, problem FROM requests WHERE id = ?", (request_id,)).fetchone()
        uid = g.user["id"]
        if row is None:
            raise ApiError(404, "not_found", "Conversation not found")
        if uid == row["user_id"]:
            try:
                thread_helper = int(helper_param)
            except (TypeError, ValueError):
                raise ApiError(400, "helper_required", "Choose which helper you are chatting with.")
        elif g.user["role"] == "helper":
            thread_helper = uid
        else:
            raise ApiError(404, "not_found", "Conversation not found")
        offer = conn.execute("SELECT * FROM offers WHERE request_id = ? AND helper_id = ?", (request_id, thread_helper)).fetchone()
        if offer is None:
            raise ApiError(404, "not_found", "Conversation not found")
        return row, thread_helper, offer

    def can_send(row, offer):
        return row["status"] not in d.FINISHED and offer["status"] in ("interested", "price_proposed", "accepted")

    @app.route("/api/requests/<int:request_id>/chat", methods=["GET"])
    @d.login_required()
    def get_chat(request_id):
        conn = d.get_db()
        try:
            row, thread_helper, offer = chat_thread(conn, request_id, request.args.get("helperId"))
            uid = g.user["id"]
            conn.execute("UPDATE messages SET read_at = ? WHERE request_id = ? AND helper_id = ? AND sender_id <> ? AND read_at IS NULL",
                         (d.now_iso(), request_id, thread_helper, uid))
            conn.commit()
            rows = conn.execute(
                "SELECT m.id, m.sender_id, m.body, m.created_at, m.read_at, u.full_name FROM messages m JOIN users u ON u.id = m.sender_id "
                "WHERE m.request_id = ? AND m.helper_id = ? ORDER BY m.id DESC LIMIT 200", (request_id, thread_helper)).fetchall()
            rows.reverse()
            other_id = thread_helper if uid == row["user_id"] else row["user_id"]
            other = conn.execute("SELECT full_name FROM users WHERE id = ?", (other_id,)).fetchone()
            closed = None
            if row["status"] in d.FINISHED:
                closed = "This request has ended, so the chat is read-only."
            elif offer["status"] not in ("interested", "price_proposed", "accepted"):
                closed = "This conversation is closed (the arrangement ended), so it is read-only."
            return jsonify({"requestCode": code_of(request_id), "otherName": other["full_name"] if other else "", "helperId": thread_helper,
                            "canSend": can_send(row, offer), "closedReason": closed,
                            "messages": [{"id": m["id"], "senderName": m["full_name"], "mine": m["sender_id"] == uid, "body": m["body"],
                                          "createdAt": m["created_at"], "read": m["read_at"] is not None} for m in rows]})
        finally:
            conn.close()

    @app.route("/api/requests/<int:request_id>/chat", methods=["POST"])
    @d.login_required()
    def send_chat(request_id):
        data = request.get_json(silent=True) or {}
        body = str(data.get("body") or "").strip()
        if not body:
            raise ApiError(400, "empty_message", "Type a message first.")
        if len(body) > MAX_MESSAGE:
            raise ApiError(400, "too_long", f"Messages can be up to {MAX_MESSAGE} characters.")
        uid = g.user["id"]
        now = time.time()
        with CHAT_LOCK:
            recent = [t for t in CHAT_CALLS.get(uid, []) if now - t < 60]
            if len(recent) >= MAX_MESSAGES_PER_MINUTE:
                raise ApiError(429, "slow_down", "You are sending messages too quickly. Please wait a moment.")
            CHAT_CALLS[uid] = recent + [now]
        conn = d.get_db()
        try:
            row, thread_helper, offer = chat_thread(conn, request_id, data.get("helperId"))
            if not can_send(row, offer):
                raise ApiError(409, "chat_closed", "This conversation is closed, so you can't send messages.")
            stamp = d.now_iso()
            new_id = conn.execute("INSERT INTO messages (request_id, helper_id, sender_id, body, created_at) VALUES (?, ?, ?, ?, ?) RETURNING id",
                                  (request_id, thread_helper, uid, body, stamp)).fetchone()["id"]
            conn.commit()
            return jsonify({"id": new_id, "senderName": g.user["full_name"], "mine": True, "body": body, "createdAt": stamp, "read": False}), 201
        finally:
            conn.close()

    # ------------------------------------------------------------------ NOTIFICATIONS (in-app only)
    @app.route("/api/notifications", methods=["GET"])
    @d.login_required()
    def list_notifications():
        conn = d.get_db()
        try:
            rows = conn.execute("SELECT id, kind, request_id, title, body, created_at, read_at FROM notifications WHERE user_id = ? ORDER BY id DESC LIMIT 30", (g.user["id"],)).fetchall()
            unread = conn.execute("SELECT COUNT(*) AS n FROM notifications WHERE user_id = ? AND read_at IS NULL", (g.user["id"],)).fetchone()["n"]
        finally:
            conn.close()
        return jsonify({"unreadCount": int(unread), "items": [{"id": r["id"], "kind": r["kind"], "requestId": r["request_id"], "title": r["title"],
                        "body": r["body"], "createdAt": r["created_at"], "read": r["read_at"] is not None} for r in rows]})

    @app.route("/api/notifications/read", methods=["POST"])
    @d.login_required()
    def read_notifications():
        conn = d.get_db()
        try:
            conn.execute("UPDATE notifications SET read_at = ? WHERE user_id = ? AND read_at IS NULL", (d.now_iso(), g.user["id"]))
            conn.commit()
        finally:
            conn.close()
        return jsonify({"message": "ok"})

    @app.route("/api/notifications/summary", methods=["GET"])
    @d.login_required()
    def notification_summary():
        uid = g.user["id"]
        conn = d.get_db()
        try:
            n = conn.execute("SELECT COUNT(*) AS n FROM notifications WHERE user_id = ? AND read_at IS NULL", (uid,)).fetchone()["n"]
            c = conn.execute("SELECT COUNT(*) AS n FROM messages m JOIN requests r ON r.id = m.request_id "
                             "WHERE m.sender_id <> ? AND m.read_at IS NULL AND (r.user_id = ? OR m.helper_id = ?)", (uid, uid, uid)).fetchone()["n"]
        finally:
            conn.close()
        return jsonify({"unreadNotifications": int(n), "unreadChats": int(c)})

    # ------------------------------------------------------------------ REPORTS
    @app.route("/api/reports", methods=["POST"])
    @d.login_required()
    def create_report():
        """Report suspicious or inappropriate behaviour of the other person on a request. Reports are saved for review."""
        data = request.get_json(silent=True) or {}
        reason = str(data.get("reason") or "").strip()
        details = str(data.get("details") or "").strip()[:MAX_NOTE]
        if reason not in REPORT_REASONS:
            raise ApiError(400, "invalid_reason", "Please choose a reason.")
        try:
            request_id = int(data.get("requestId"))
        except (TypeError, ValueError):
            raise ApiError(400, "invalid_request", "requestId is required.")
        uid = g.user["id"]
        conn = d.get_db()
        try:
            row = load_request(conn, request_id)
            if uid == row["user_id"]:
                try:
                    target = int(data.get("helperId") or row["helper_id"] or 0)
                except (TypeError, ValueError):
                    target = 0
                related = target and (target == row["helper_id"] or conn.execute("SELECT id FROM offers WHERE request_id = ? AND helper_id = ?", (request_id, target)).fetchone())
            elif g.user["role"] == "helper" and (uid == row["helper_id"] or conn.execute("SELECT id FROM offers WHERE request_id = ? AND helper_id = ?", (request_id, uid)).fetchone()):
                target, related = row["user_id"], True
            else:
                raise ApiError(404, "not_found", "Request not found")
            if not related or not target or target == uid:
                raise ApiError(400, "invalid_target", "You can only report the other person on this request.")
            try:
                conn.execute("INSERT INTO reports (reporter_id, reported_user_id, request_id, reason, details, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                             (uid, target, request_id, reason, details, d.now_iso()))
                conn.commit()
            except d.INTEGRITY_ERRORS:
                conn.rollback()
                raise ApiError(409, "already_reported", "You have already reported this person for this request.")
        finally:
            conn.close()
        print(f"[HelpHub] REPORT saved for request {code_of(request_id)} ({reason})")
        return jsonify({"message": "Thank you. Your report was saved."}), 201

    # ------------------------------------------------------------------ PAYMENT REPORTS (never verification)
    @app.route("/api/requests/<int:request_id>/payment-report", methods=["PUT"])
    @d.login_required()
    def payment_report(request_id):
        """Each person can REPORT that payment was made / received. HelpHub does not verify payments."""
        conn = d.get_db()
        try:
            row = load_request(conn, request_id)
            uid = g.user["id"]
            if uid not in (row["user_id"], row["helper_id"]):
                raise ApiError(404, "not_found", "Request not found")
            if (row["service_type"] or "free") != "paid" or not row["agreed_price_inr"]:
                raise ApiError(409, "not_paid_service", "Only paid requests with an agreed price have a payment report.")
            if row["status"] != "Completed":
                raise ApiError(409, "not_completed", "You can report payment after the request is completed.")
            column = "payment_user_reported_at" if uid == row["user_id"] else "payment_helper_reported_at"
            conn.execute(f"UPDATE requests SET {column} = ? WHERE id = ? AND {column} IS NULL", (d.now_iso(), request_id))
            conn.commit()
            return jsonify(d.public_dict(load_request(conn, request_id)))
        finally:
            conn.close()

    # ------------------------------------------------------------------ HELPER PROFILE
    def may_view_helper(conn, helper_id):
        uid = g.user["id"]
        if uid == helper_id:
            return True
        return bool(conn.execute(
            "SELECT r.id FROM requests r WHERE r.user_id = ? AND (r.helper_id = ? OR r.id IN (SELECT request_id FROM offers WHERE helper_id = ?)) LIMIT 1",
            (uid, helper_id, helper_id)).fetchone())

    @app.route("/api/helpers/<int:helper_id>/profile", methods=["GET"])
    @d.login_required()
    def helper_profile(helper_id):
        """Name, categories, rating, review count, completed jobs and recent reviews. Never a phone number."""
        conn = d.get_db()
        try:
            if not may_view_helper(conn, helper_id):
                raise ApiError(404, "not_found", "Helper not found")
            info = helper_summary(conn, helper_id)
            reviews = conn.execute("SELECT rating, feedback, rated_at, name FROM requests WHERE helper_id = ? AND rating IS NOT NULL ORDER BY rated_at DESC LIMIT 5", (helper_id,)).fetchall()
        finally:
            conn.close()
        info["reviews"] = [{"rating": r["rating"], "feedback": r["feedback"] or "", "date": r["rated_at"], "by": (r["name"] or "User").split(" ")[0]} for r in reviews]
        return jsonify(info)

    @app.route("/api/helpers/<int:helper_id>/photo", methods=["GET"])
    @d.login_required()
    def helper_photo(helper_id):
        conn = d.get_db()
        try:
            if not may_view_helper(conn, helper_id):
                raise ApiError(404, "not_found", "Helper not found")
            row = conn.execute("SELECT avatar FROM users WHERE id = ?", (helper_id,)).fetchone()
        finally:
            conn.close()
        if not row or not row["avatar"]:
            raise ApiError(404, "not_found", "No photo")
        return jsonify({"photo": row["avatar"]})

    @app.route("/api/profile/services", methods=["GET"])
    @d.login_required("helper")
    def get_services():
        conn = d.get_db()
        try:
            row = conn.execute("SELECT services FROM users WHERE id = ?", (g.user["id"],)).fetchone()
        finally:
            conn.close()
        return jsonify({"services": d.services_from(row["services"] if row else ""), "all": d.CATEGORIES})

    @app.route("/api/profile/services", methods=["PUT"])
    @d.login_required("helper")
    def put_services():
        chosen = (request.get_json(silent=True) or {}).get("services")
        if not isinstance(chosen, list) or any(c not in d.CATEGORIES for c in chosen):
            raise ApiError(400, "invalid_services", "Choose from the listed categories.")
        unique = []
        for c in chosen:
            if c not in unique:
                unique.append(c)
        conn = d.get_db()
        try:
            conn.execute("UPDATE users SET services = ?, updated_at = ? WHERE id = ?", ("|".join(unique), d.now_iso(), g.user["id"]))
            conn.commit()
        finally:
            conn.close()
        return jsonify({"services": unique})
