from flask import Blueprint, request, jsonify
from sqlalchemy import func
from extensions import db
from models.tables import Class, EnrollmentRequest
from middleware.auth_guard import require_admin
import logging
from datetime import date

logger = logging.getLogger(__name__)
classes_bp = Blueprint("classes", __name__)

LANGUAGES    = {"English", "German", "Japanese", "French"}
VALID_STATUS = {"upcoming", "ongoing", "completed", "paused"}
VALID_REQ_ST = {"new", "contacted", "enrolled", "declined"}
UPDATABLE_FIELDS = {"name","language","level","instructor","description","schedule","start_date","max_seats","enrolled_count","price","status"}

def _parse_date(value):
    if not value: return None
    return date.fromisoformat(str(value)[:10])

@classes_bp.get("/classes")
def public_list_classes():
    try:
        statuses = [s.strip() for s in request.args.get("status","ongoing,upcoming").split(",") if s.strip() in VALID_STATUS] or ["ongoing","upcoming"]
        language = request.args.get("language","").strip()
        q = Class.query.filter(Class.status.in_(statuses))
        if language and language in LANGUAGES:
            q = q.filter(Class.language == language)
        return jsonify([c.to_dict() for c in q.order_by(Class.status, Class.created_at).all()])
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@classes_bp.post("/classes/<class_id>/interest")
def submit_interest(class_id):
    body = request.get_json(silent=True) or {}
    name  = str(body.get("name","")).strip()
    email = str(body.get("email","")).strip()
    if not name or not email or "@" not in email:
        return jsonify({"error": "Valid name and email required."}), 400
    cls = db.session.get(Class, class_id)
    if not cls: return jsonify({"error": "Class not found."}), 404
    if cls.status in ("completed","paused"): return jsonify({"error": "Class not accepting requests."}), 409
    if EnrollmentRequest.query.filter_by(class_id=class_id, email=email).first():
        return jsonify({"ok": True, "message": "We already have your request!"})
    try:
        db.session.add(EnrollmentRequest(class_id=class_id, class_name=cls.name, name=name, email=email, phone=body.get("phone") or None, message=body.get("message") or None))
        db.session.commit()
        return jsonify({"ok": True, "message": "Request received!"}), 201
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

@classes_bp.get("/admin/classes")
@require_admin
def admin_list_classes():
    try:
        classes = Class.query.order_by(Class.created_at.desc()).all()
        pending_rows = db.session.query(EnrollmentRequest.class_id, func.count(EnrollmentRequest.id)).filter(EnrollmentRequest.status=="new").group_by(EnrollmentRequest.class_id).all()
        pending = {cid: n for cid,n in pending_rows}
        result = []
        for c in classes:
            d = c.to_dict(); d["pending_requests"] = pending.get(c.id,0); result.append(d)
        return jsonify(result)
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@classes_bp.post("/admin/classes")
@require_admin
def admin_create_class():
    body = request.get_json(silent=True) or {}
    missing = [f for f in ("name","language","level","schedule") if not str(body.get(f,"")).strip()]
    if missing: return jsonify({"error": f"Missing: {missing}"}), 400
    if body["language"] not in LANGUAGES: return jsonify({"error": "Invalid language."}), 400
    status = body.get("status","upcoming")
    if status not in VALID_STATUS: return jsonify({"error": "Invalid status."}), 400
    try:
        cls = Class(name=body["name"].strip(), language=body["language"], level=body.get("level","").strip(), instructor=body.get("instructor","TBD").strip(), description=(body.get("description","") or "").strip() or None, schedule=body["schedule"].strip(), start_date=_parse_date(body.get("start_date")), max_seats=max(1,int(body.get("max_seats",20))), enrolled_count=max(0,int(body.get("enrolled_count",0))), price=body.get("price","Contact us").strip(), status=status)
        db.session.add(cls); db.session.commit()
        return jsonify(cls.to_dict()), 201
    except Exception as e:
        db.session.rollback(); return jsonify({"error": str(e)}), 500

@classes_bp.patch("/admin/classes/<class_id>")
@require_admin
def admin_update_class(class_id):
    body = request.get_json(silent=True) or {}
    payload = {k:v for k,v in body.items() if k in UPDATABLE_FIELDS}
    if not payload: return jsonify({"error": "Nothing to update."}), 400
    cls = db.session.get(Class, class_id)
    if not cls: return jsonify({"error": "Class not found."}), 404
    try:
        if "enrolled_count" in payload: payload["enrolled_count"] = max(0,int(payload["enrolled_count"]))
        if "max_seats" in payload: payload["max_seats"] = max(1,int(payload["max_seats"]))
        if "start_date" in payload: payload["start_date"] = _parse_date(payload["start_date"])
        for k,v in payload.items(): setattr(cls,k,v)
        db.session.commit(); return jsonify(cls.to_dict())
    except Exception as e:
        db.session.rollback(); return jsonify({"error": str(e)}), 500

@classes_bp.delete("/admin/classes/<class_id>")
@require_admin
def admin_delete_class(class_id):
    try:
        EnrollmentRequest.query.filter_by(class_id=class_id).delete()
        Class.query.filter_by(id=class_id).delete()
        db.session.commit(); return jsonify({"ok": True})
    except Exception as e:
        db.session.rollback(); return jsonify({"error": str(e)}), 500

@classes_bp.get("/admin/classes/requests")
@require_admin
def admin_list_requests():
    try:
        status_filter = request.args.get("status","")
        q = EnrollmentRequest.query.order_by(EnrollmentRequest.created_at.desc())
        if status_filter in VALID_REQ_ST: q = q.filter(EnrollmentRequest.status==status_filter)
        return jsonify([r.to_dict() for r in q.all()])
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@classes_bp.patch("/admin/classes/requests/<req_id>")
@require_admin
def admin_update_request(req_id):
    body = request.get_json(silent=True) or {}
    new_status = body.get("status")
    if new_status not in VALID_REQ_ST: return jsonify({"error": "Invalid status."}), 400
    req = db.session.get(EnrollmentRequest, req_id)
    if not req: return jsonify({"error": "Request not found."}), 404
    try:
        req.status = new_status; db.session.commit(); return jsonify(req.to_dict())
    except Exception as e:
        db.session.rollback(); return jsonify({"error": str(e)}), 500
