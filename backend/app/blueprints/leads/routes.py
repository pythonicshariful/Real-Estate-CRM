from flask import request, jsonify, current_app
from app.blueprints.leads import leads_bp
from app.models import Opportunity, Contact, CallLog, Appointment, PipelineStage, AppointmentStatus, Objection, ObjectionCategory, Reservation, Note, PipelineHistory, db, UserRole, AuditLog, User, DurationBand, ActivityOutcome, ActivityType, Inquiry, Plot, PlotStatus, Installment, CancellationRequest, PaymentMethod, InstallmentStatus, CancellationStatus, CoachingLog, Event, utc_iso, get_temperature_options, clean_phone_str, FinalResult, parse_input_datetime, claim_lead_if_unclaimed
from flask_jwt_extended import jwt_required, get_jwt_identity, get_jwt
from datetime import datetime, timezone, timedelta
from decimal import Decimal
import os
from app.utils.rbac import is_admin


def _check_lead_access(lead, role, user_id):
    """Returns True if user can access this lead."""
    if is_admin(role):
        return True
    return lead.assigned_to_id == user_id


def _ensure_lead_access(lead, role, user_id):
    """Access check that self-claims unclaimed leads (deploy 28).

    Like _check_lead_access, except a non-admin who reaches a lead that
    is unassigned (or parked on an Admin account) claims it instead of
    being denied — see claim_lead_if_unclaimed in app/models.py. Used by
    the lead-detail reads and the everyday write actions (update, exit,
    star, temperature, log call). Destructive actions (delete,
    bulk-delete calls) keep the strict _check_lead_access.
    """
    if is_admin(role):
        return True
    return claim_lead_if_unclaimed(lead, user_id)

@leads_bp.route('/', methods=['GET'])
@jwt_required()
def get_leads():
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    
    query = db.session.query(Opportunity, Contact).outerjoin(
        Contact, Opportunity.contact_id == Contact.id
    ).filter(Opportunity.is_deleted == False)

    # Visibility (corrected per owner): ADMIN sees all leads; every
    # other role (incl. LEAD_OWNER) sees only their own assigned leads.
    # Private manager assessment is still hidden below for non-managers.
    if not is_admin(role):
        query = query.filter(Opportunity.assigned_to_id == user_id)

    # Optional filters
    stage = request.args.get('stage')
    if stage:
        try:
            query = query.filter(Opportunity.pipeline_stage == PipelineStage[stage])
        except KeyError:
            pass

    owner_id = request.args.get('owner_id')
    if owner_id and is_admin(role):
        if owner_id == 'none':
            query = query.filter(Opportunity.assigned_to_id == None)
        elif owner_id.isdigit():
            query = query.filter(Opportunity.assigned_to_id == int(owner_id))

    # Source filter — matches the contact's source (e.g. "Meta Lead Ads").
    source = (request.args.get('source') or '').strip()
    if source:
        query = query.filter(Contact.source.ilike(source))

    # Created-date range (YYYY-MM-DD, Bangladesh dates). Stored created_at
    # is naive UTC, so compare in UTC: a Dhaka date D covers
    # D 00:00 +06 (= D-1 18:00 UTC) to D+1 00:00 +06 (= D 18:00 UTC).
    _dhaka = timezone(timedelta(hours=6))
    _bad_date = False
    created_from = (request.args.get('created_from') or '').strip()
    if created_from:
        try:
            _from = datetime.strptime(created_from, '%Y-%m-%d').replace(tzinfo=_dhaka)
            query = query.filter(Opportunity.created_at >= _from.astimezone(timezone.utc).replace(tzinfo=None))
        except ValueError:
            _bad_date = True
    created_to = (request.args.get('created_to') or '').strip()
    if created_to:
        try:
            _to = datetime.strptime(created_to, '%Y-%m-%d').replace(tzinfo=_dhaka) + timedelta(days=1)
            query = query.filter(Opportunity.created_at < _to.astimezone(timezone.utc).replace(tzinfo=None))
        except ValueError:
            _bad_date = True
    if _bad_date:
        return jsonify({"error": "created_from/created_to must be YYYY-MM-DD"}), 400

    # Follow-up due filter, on next_action_deadline (Dhaka day boundaries):
    # overdue = deadline already passed; today = deadline falls today
    # (Dhaka); upcoming = deadline after today.
    followup = (request.args.get('followup') or '').strip().lower()
    if followup in ('overdue', 'today', 'upcoming'):
        # Deadlines are stored as naive UTC (see parse_input_datetime);
        # the day buckets are Dhaka calendar days expressed in UTC.
        _now_utc = datetime.now(timezone.utc)
        _today_dhaka = _now_utc.astimezone(_dhaka).date()
        _day_start = datetime(_today_dhaka.year, _today_dhaka.month, _today_dhaka.day, tzinfo=_dhaka)
        _day_end = _day_start + timedelta(days=1)
        _ds = _day_start.astimezone(timezone.utc).replace(tzinfo=None)
        _de = _day_end.astimezone(timezone.utc).replace(tzinfo=None)
        if followup == 'overdue':
            query = query.filter(Opportunity.next_action_deadline.isnot(None),
                                 Opportunity.next_action_deadline < _now_utc.replace(tzinfo=None))
        elif followup == 'today':
            query = query.filter(Opportunity.next_action_deadline >= _ds,
                                 Opportunity.next_action_deadline < _de)
        else:  # upcoming
            query = query.filter(Opportunity.next_action_deadline >= _de)

    leads_and_contacts = query.order_by(Opportunity.created_at.desc()).all()
    
    result = []
    for lead, contact in leads_and_contacts:
        data = lead.to_dict()
        inquiry = lead.inquiry
        campaign_source = (inquiry.utm_campaign or inquiry.campaign_id) if inquiry else (contact.source if contact else 'Direct')
        data["campaign_source"] = campaign_source
        if contact:
            data["contact"] = {
                "full_name": contact.full_name,
                "email": contact.email,
                "phone": clean_phone_str(contact.phone_raw),
                "source": contact.source,
                "job_title": contact.job_title,
                "profession": contact.profession or lead.questionnaire_answers.get('profession') if lead.questionnaire_answers else contact.profession,
                "service_type": contact.service_type or lead.service_type,
            }
        
        # Field-level permission: hide private manager assessment from non-managers
        if role not in ('MANAGER', 'GM', 'CEO', 'ADMIN'):
            data.pop('manager_assessment', None)
            data.pop('manager_label', None)
            
        result.append(data)
        
    return jsonify(result)

@leads_bp.route('/', methods=['POST'])
@jwt_required()
def create_lead():
    from app.schemas import LeadCreateSchema
    from marshmallow import ValidationError
    from app.utils.security import sanitize_input
    
    schema = LeadCreateSchema()
    try:
        validated_data = schema.load(request.json or {})
    except ValidationError as err:
        return jsonify({"status": "error", "code": 400, "message": "Validation Error", "details": err.messages}), 400
        
    user_id = int(get_jwt_identity())
    
    phone = sanitize_input(validated_data['phone'])
    full_name = sanitize_input(validated_data['full_name'])
    email = sanitize_input(validated_data.get('email'))
    source = sanitize_input(validated_data.get('source'))
    profession = sanitize_input(validated_data.get('profession'))
    service_type = sanitize_input(validated_data.get('service_type'))
    activity_label = sanitize_input(validated_data.get('activity_label'))
    questionnaire_answers = validated_data.get('questionnaire_answers') or {}
    force_create = validated_data.get('force_create', False)

    from app.utils.phone import normalize_phone, find_existing_contact
    phone_norm = normalize_phone(phone)
    contact = find_existing_contact(phone=phone, email=email)

    if contact and not force_create:
        terminal_stages = ['SOLD', 'CLOSED_LOST', 'INVALID', 'BOUGHT_ELSEWHERE', 'UNREACHABLE']
        active_opp = Opportunity.query.filter_by(
            contact_id=contact.id,
            is_deleted=False
        ).filter(~Opportunity.pipeline_stage.in_(terminal_stages)).order_by(Opportunity.created_at.desc()).first()

        if active_opp:
            assigned_name = active_opp.assigned_to.full_name if active_opp.assigned_to else "Unassigned"
            stage_str = active_opp.pipeline_stage.value if hasattr(active_opp.pipeline_stage, 'value') else str(active_opp.pipeline_stage)
            return jsonify({
                "status": "error",
                "code": 409,
                "is_duplicate": True,
                "message": f"Duplicate Lead: {contact.full_name} is already an active lead (Assigned: {assigned_name} | Stage: {stage_str}).",
                "details": {
                    "contact_id": contact.id,
                    "opportunity_id": active_opp.id,
                    "contact_name": contact.full_name,
                    "phone": clean_phone_str(contact.phone_raw) or contact.phone_normalized,
                    "stage": stage_str,
                    "assigned_to": assigned_name
                }
            }), 409

    if not contact:
        contact = Contact(
            full_name=full_name,
            phone_raw=phone,
            phone_normalized=phone_norm or phone,
            email=email,
            source=source,
            profession=profession,
            service_type=service_type
        )
        db.session.add(contact)
        db.session.flush()
    else:
        if profession and not contact.profession:
            contact.profession = profession
        if service_type and not contact.service_type:
            contact.service_type = service_type
        if email and not contact.email:
            contact.email = email
        if phone_norm and not contact.phone_normalized:
            contact.phone_normalized = phone_norm
        
    project_id = validated_data.get('project_id')

    # Assignment: a Lead Owner creating a lead keeps it; an Admin/Manager
    # creating one on behalf of the team should not own it. Route those to a
    # Lead Owner using the schedule-aware auto-assignment (falling back to
    # round-robin across active owners when nobody is inside their window).
    assigned_to_id = user_id
    if is_admin(get_jwt().get('role')):
        try:
            from app.tasks import assign_lead_owner_auto
            auto_owner = assign_lead_owner_auto()
            if auto_owner:
                assigned_to_id = auto_owner.id
        except Exception as assign_err:
            current_app.logger.warning(f'Auto-assign on manual lead create failed: {assign_err}')

    # raw_payload is a JSON column — Decimal (from budget_min/budget_max)
    # and datetime values are not JSON-serializable, so coerce them here.
    # Without this, any lead created with a budget raises a 500.
    raw_payload = {
        k: (float(v) if isinstance(v, Decimal) else v)
        for k, v in validated_data.items()
    }

    inquiry = Inquiry(
        contact_id=contact.id,
        utm_source=source if source else 'MANUAL',
        project_interest=validated_data.get('project_interest'),
        original_phone_raw=phone,
        budget_min=validated_data.get('budget_min'),
        budget_max=validated_data.get('budget_max'),
        raw_payload=raw_payload,
        submitted_at=datetime.now(timezone.utc),
    )
    db.session.add(inquiry)
    db.session.flush()
        
    opp = Opportunity(
        contact_id=contact.id,
        inquiry_id=inquiry.id,
        assigned_to_id=assigned_to_id,
        project_id=project_id,
        pipeline_stage=PipelineStage.NEW,
        service_type=service_type,
        activity_label=activity_label,
        questionnaire_answers=questionnaire_answers
    )
    db.session.add(opp)
    db.session.flush() # flush to get opp.id
    
    audit = AuditLog(
        user_id=user_id,
        table_name='opportunities',
        record_id=opp.id,
        action='INSERT',
        field_name='lead',
        activity_label=activity_label,
        new_value=f"Created Lead: {contact.full_name}"
    )
    db.session.add(audit)
    db.session.commit()
    
    result = opp.to_dict()
    result["contact"] = {
        "full_name": contact.full_name,
        "email": contact.email,
        "phone": clean_phone_str(contact.phone_raw),
        "source": contact.source,
        "profession": contact.profession,
        "service_type": contact.service_type or opp.service_type,
    }
    return jsonify(result), 201

@leads_bp.route('/<int:id>', methods=['GET'])
@jwt_required()
def get_lead(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403
    
    return jsonify(lead.to_dict())

@leads_bp.route('/<int:id>/profile', methods=['GET'])
@jwt_required()
def get_lead_profile(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())

    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403

    contact = Contact.query.get(lead.contact_id)
    call_logs = CallLog.query.filter_by(opportunity_id=id).order_by(CallLog.created_at.desc()).all()
    appointments = Appointment.query.filter_by(opportunity_id=id).order_by(Appointment.appointment_datetime.asc()).all()
    objections = Objection.query.filter_by(opportunity_id=id).all()
    reservations = Reservation.query.filter_by(opportunity_id=id).first()
    notes = Note.query.filter_by(opportunity_id=id).order_by(Note.created_at.desc()).all()
    history = PipelineHistory.query.filter_by(opportunity_id=id).order_by(PipelineHistory.changed_at.desc()).all()

    # Consolidate Timeline
    timeline_items = []
    
    # Calls — recordings are visible to managers, and to the lead owner /
    # the person who logged the call for their own calls. Without this,
    # a Lead Owner who uploads a recording can never see or play it back
    # in their own lead history.
    def format_rec_url(fname, logged_by_id=None):
        if not fname: return None
        can_access = role in ('ADMIN', 'MANAGER', 'GM', 'CEO') or logged_by_id == user_id or lead.assigned_to_id == user_id
        if not can_access: return None
        # If it is a full URL or stored filename in B2
        if fname.startswith('http'):
            # If it's a backblazeb2 URL, refresh with fresh signature if possible
            if 'backblazeb2.com' in fname:
                import urllib.parse
                parsed = urllib.parse.urlparse(fname)
                path_parts = parsed.path.strip('/').split('/')
                if len(path_parts) >= 2:
                    raw_filename = path_parts[-1]
                    from app.tasks import generate_b2_presigned_url
                    fresh_url = generate_b2_presigned_url(raw_filename, expires_in=86400)
                    if fresh_url:
                        return fresh_url
            return fname
        import urllib.parse
        return f"/uploads/recordings/{urllib.parse.quote(fname)}"
        
    for c in call_logs:
        _rec_name = None
        if c.recording_filename:
            import urllib.parse as _up
            _rec_name = _up.unquote(_up.urlparse(c.recording_filename).path.rstrip('/').split('/')[-1]) if c.recording_filename.startswith('http') else c.recording_filename
        timeline_items.append({
            "type": "CALL",
            "date": utc_iso(c.created_at) if c.created_at else None,
            "connected": c.connected,
            "notes": c.notes,
            "recording_url": format_rec_url(c.recording_filename, c.logged_by_id),
            "recording_filename": _rec_name if format_rec_url(c.recording_filename, c.logged_by_id) else None,
        })
        
    # Notes
    for n in notes:
        timeline_items.append({
            "type": "NOTE",
            "date": utc_iso(n.created_at) if n.created_at else None,
            "content": n.content,
        })
        
    # History
    for h in history:
        timeline_items.append({
            "type": "STAGE_CHANGE",
            "date": utc_iso(h.changed_at) if h.changed_at else None,
            "from_stage": h.from_stage.value if h.from_stage else None,
            "to_stage": h.to_stage.value if h.to_stage else None,
            "notes": h.notes,
        })
        
    # Appointments
    for a in appointments:
        timeline_items.append({
            "type": "APPOINTMENT",
            "date": utc_iso(a.created_at) if a.created_at else None,
            "appointment_datetime": utc_iso(a.appointment_datetime) if a.appointment_datetime else None,
            "status": a.status.value if a.status else None,
            "location": a.location,
        })

    # Linked calendar Events — keeps the lead <-> event connection visible
    # in the lead profile (drawer timeline), colour-coded to the owner.
    for ev in Event.query.filter_by(lead_id=id).order_by(Event.start_datetime.asc()).all():
        _ev_owner = ev.resolved_owner()
        timeline_items.append({
            "type": "EVENT",
            "id": ev.id,
            "date": utc_iso(ev.start_datetime) if ev.start_datetime else None,
            "title": ev.title,
            "event_type": ev.event_type,
            "location": ev.location,
            "status": ev.status or "SCHEDULED",
            "priority": ev.priority or "NORMAL",
            "description": ev.description,
            "color": _ev_owner.calendar_color if _ev_owner else "#6366f1",
            "owner_name": _ev_owner.full_name if _ev_owner else None,
        })

    # Sort timeline by date descending
    timeline_items.sort(key=lambda x: x["date"] or "", reverse=True)

    profile = lead.to_dict()
    if contact:
        profile["contact"] = {
            "full_name": contact.full_name,
            "email": contact.email,
            "phone": clean_phone_str(contact.phone_raw),
            "source": contact.source,
            "profession": contact.profession,
            "service_type": contact.service_type or lead.service_type,
            "job_title": contact.job_title,
            "address": contact.address,
            "city": contact.city,
        }
    profile["call_logs"] = [{
        "id": c.id,
        "connected": c.connected,
        "notes": c.notes,
        "outcome": c.outcome.value if c.outcome else None,
        "activity_label": c.activity_label,
        "created_at": utc_iso(c.created_at) if c.created_at else None,
        "recording_url": format_rec_url(c.recording_filename, c.logged_by_id),
    } for c in call_logs]
    profile["appointments"] = [{
        "id": a.id,
        "appointment_datetime": utc_iso(a.appointment_datetime) if a.appointment_datetime else None,
        "location": a.location,
        "status": a.status.value if a.status else None,
    } for a in appointments]
    profile["objections"] = [{
        "id": o.id,
        "category": o.category.value if o.category else None,
        "specific_objection": o.specific_objection,
        "resolved": o.resolved,
    } for o in objections]
    # Notes for this lead — lead-details.html renders its Notes section
    # from profile["notes"]; without this it always showed "No notes
    # recorded yet." even when notes existed (they were only added to
    # the timeline, as NOTE items carrying `content`).
    profile["notes"] = [n.to_dict() for n in notes]
    profile["reservation"] = {
        "unit_reference": reservations.unit_reference,
        "booking_amount": str(reservations.booking_amount),
    } if reservations else None
    
    # Extract Custom Questionnaire & Dynamic Form Answers
    profile["custom_fields"] = []
    answers = dict(lead.questionnaire_answers or {})

    # Fallback to Inquiry payload if answers is empty
    if not answers and lead.inquiry and lead.inquiry.raw_payload:
        rp = lead.inquiry.raw_payload
        if isinstance(rp, dict):
            if "questionnaire" in rp and isinstance(rp["questionnaire"], dict):
                answers = rp["questionnaire"]
            elif "lead_data" in rp and isinstance(rp["lead_data"], dict):
                field_data = rp["lead_data"].get("field_data", [])
                for f in field_data:
                    n = f.get("name")
                    vals = f.get("values", [])
                    if n not in ["full_name", "name", "email", "phone_number", "phone"] and vals:
                        answers[n] = vals[0]

    from app.models import LeadQuestionnaireQuestion
    questions = LeadQuestionnaireQuestion.query.filter_by(is_active=True).order_by(LeadQuestionnaireQuestion.order_index.asc()).all()
    if not questions:
        LeadQuestionnaireQuestion.seed_defaults()
        questions = LeadQuestionnaireQuestion.query.filter_by(is_active=True).order_by(LeadQuestionnaireQuestion.order_index.asc()).all()

    questionnaire_list = []
    seen_keys = set()
    for q in questions:
        seen_keys.add(q.question_key)
        val = answers.get(q.question_key)
        if val is None or val == "":
            if q.question_key == 'profession' and contact:
                val = contact.profession
            elif q.question_key == 'service_type':
                val = lead.service_type or (contact.service_type if contact else None)
            elif q.question_key == 'project_interest':
                val = lead.project.name if lead.project else (lead.inquiry.project_interest if lead.inquiry else None)

        val_str = str(val) if val is not None else ""
        questionnaire_list.append({
            "key": q.question_key,
            "text": q.question_text,
            "field_type": q.field_type or "text",
            "options": q.options or [],
            "value": val_str,
            "is_required": q.is_required
        })
        profile["custom_fields"].append({
            "name": q.question_text,
            "key": q.question_key,
            "value": val_str
        })

    # Append any remaining keys not in standard questions
    for k, v in answers.items():
        if k not in seen_keys:
            val_str = str(v) if v is not None else ""
            profile["custom_fields"].append({
                "name": k.replace('_', ' ').title(),
                "key": k,
                "value": val_str
            })
            questionnaire_list.append({
                "key": k,
                "text": k.replace('_', ' ').title(),
                "field_type": "text",
                "options": [],
                "value": val_str,
                "is_required": False
            })

    profile["questionnaire"] = questionnaire_list
    profile["questionnaire_answers"] = answers

    profile["timeline"] = timeline_items

    # Strip restricted fields based on role
    from app.utils.rbac import strip_restricted_fields
    if role in ('MANAGER', 'GM', 'CEO', 'ADMIN'):
        profile["manager_assessment"] = lead.manager_assessment
        profile["manager_label"] = lead.manager_label
    profile = strip_restricted_fields(profile, role)

    return jsonify(profile)


@leads_bp.route('/<int:id>', methods=['PUT'])
@jwt_required()
def update_lead(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403
    
    data = request.json
    contact = lead.contact
    if contact and is_admin(role):
        new_name = data.get('full_name', contact.full_name)
        new_email = data.get('email', contact.email)
        new_phone = data.get('phone', contact.phone_raw)
        
        if new_name != contact.full_name or new_email != contact.email or new_phone != contact.phone_raw:
            from app.utils.phone import normalize_phone
            new_phone_norm = normalize_phone(new_phone) if new_phone else None
            
            # Check how many active opportunities share this contact
            shared_count = Opportunity.query.filter_by(contact_id=contact.id).count()
            
            if shared_count > 1:
                # Need to detach to avoid changing other leads
                existing_contact = None
                if new_phone_norm:
                    existing_contact = Contact.query.filter_by(phone_normalized=new_phone_norm).first()
                if not existing_contact and new_email:
                    existing_contact = Contact.query.filter_by(email=new_email).first()
                    
                if existing_contact:
                    lead.contact_id = existing_contact.id
                    existing_contact.full_name = new_name
                else:
                    new_contact = Contact(
                        full_name=new_name,
                        email=new_email,
                        phone_raw=new_phone,
                        phone_normalized=new_phone_norm,
                        source=contact.source,
                        gender=contact.gender,
                        address=contact.address,
                        consent_given=contact.consent_given,
                        consent_date=contact.consent_date
                    )
                    db.session.add(new_contact)
                    db.session.flush()
                    lead.contact_id = new_contact.id
            else:
                # Safe to update in-place
                contact.full_name = new_name
                contact.email = new_email
                contact.phone_raw = new_phone
                contact.phone_normalized = new_phone_norm
    if 'pipeline_stage' in data:
        try:
            old_stage = lead.pipeline_stage.value if lead.pipeline_stage else 'NEW'
            new_stage = data['pipeline_stage']
            target_stage = PipelineStage[new_stage]

            # Stage Gates: RESERVATION_RECEIVED requires at least 1 valid reservation
            if target_stage in (PipelineStage.RESERVATION_RECEIVED, PipelineStage.DOCUMENTATION_IN_PROCESS, PipelineStage.SOLD):
                existing_res = Reservation.query.filter_by(opportunity_id=lead.id, is_deleted=False).first()
                if not existing_res:
                    return jsonify({"error": f"Cannot advance to {new_stage} without an approved reservation"}), 400

            lead.pipeline_stage = target_stage
            now_dt = datetime.now(timezone.utc)

            # Auto-update stage milestone date tracking
            if target_stage == PipelineStage.CONNECTED and not lead.first_contact_date:
                lead.first_contact_date = now_dt
            if target_stage in (PipelineStage.VISIT_COMPLETED, PipelineStage.APPOINTMENT_CONFIRMED) and not lead.visit_date:
                lead.visit_date = now_dt
            if target_stage == PipelineStage.NEGOTIATION and not lead.negotiation_date:
                lead.negotiation_date = now_dt
            if target_stage == PipelineStage.RESERVATION_RECEIVED and not lead.booking_date:
                lead.booking_date = now_dt
            if target_stage == PipelineStage.SOLD and not lead.sold_date:
                lead.sold_date = now_dt
            if target_stage == PipelineStage.CLOSED_LOST and not lead.closed_lost_date:
                lead.closed_lost_date = now_dt
            
            audit = AuditLog(
                user_id=user_id,
                table_name='opportunities',
                record_id=lead.id,
                action='UPDATE',
                field_name='pipeline_stage',
                old_value=old_stage,
                new_value=new_stage
            )
            db.session.add(audit)

            # Record PipelineHistory
            history = PipelineHistory(
                opportunity_id=lead.id,
                from_stage=PipelineStage[old_stage] if old_stage in PipelineStage.__members__ else None,
                to_stage=target_stage,
                changed_by_id=user_id,
                changed_at=now_dt,
                notes=data.get('stage_change_notes', f"Stage changed from {old_stage} to {new_stage}")
            )
            db.session.add(history)
        except KeyError:
            return jsonify({"error": "Invalid stage"}), 400
    if 'next_action_deadline' in data and data['next_action_deadline']:
        try:
            old_deadline = lead.next_action_deadline.isoformat() if lead.next_action_deadline else None
            new_deadline = data['next_action_deadline']
            lead.next_action_deadline = parse_input_datetime(new_deadline)
            
            audit = AuditLog(
                user_id=user_id,
                table_name='opportunities',
                record_id=lead.id,
                action='UPDATE',
                field_name='next_action_deadline',
                old_value=old_deadline,
                new_value=new_deadline
            )
            db.session.add(audit)
        except ValueError:
            pass
    if 'manager_assessment' in data and is_admin(role):
        from app.utils.security import sanitize_input
        lead.manager_assessment = sanitize_input(data['manager_assessment'])

    # Update Lead profession and service_type
    if contact:
        if 'profession' in data and data['profession'] is not None:
            contact.profession = str(data['profession']).strip()
        if 'service_type' in data and data['service_type'] is not None:
            contact.service_type = str(data['service_type']).strip()
            lead.service_type = str(data['service_type']).strip()

    if 'service_type' in data and data['service_type'] is not None:
        lead.service_type = str(data['service_type']).strip()
    if 'activity_label' in data and data['activity_label'] is not None:
        lead.activity_label = str(data['activity_label']).strip()
    if 'questionnaire_answers' in data and isinstance(data['questionnaire_answers'], dict):
        cur_q = dict(lead.questionnaire_answers or {})
        cur_q.update(data['questionnaire_answers'])
        lead.questionnaire_answers = cur_q
    
    db.session.commit()
    return jsonify(lead.to_dict())

@leads_bp.route('/<int:id>/exit', methods=['POST'])
@jwt_required()
def exit_lead(id):
    lead = Opportunity.query.get_or_404(id)
    user_id = int(get_jwt_identity())
    claims = get_jwt()
    role = claims.get('role')
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    # The web UI (leads drawer + lead-details) sends 'target_stage'; accept
    # both key names — reading only 'exit_stage' made every exit fail with
    # "Invalid exit stage" (QA 2026-11-04).
    exit_stage_str = data.get('exit_stage') or data.get('target_stage')
    if exit_stage_str not in ('NURTURE', 'CLOSED_LOST', 'INVALID', 'BOUGHT_ELSEWHERE', 'UNREACHABLE'):
        return jsonify({"error": "Invalid exit stage"}), 400

    target_stage = PipelineStage[exit_stage_str]
    old_stage = lead.pipeline_stage.value if lead.pipeline_stage else 'NEW'

    # Section A & M-06: CLOSED_LOST requirements
    if target_stage == PipelineStage.CLOSED_LOST:
        reason_code = data.get('reason_code')
        if not reason_code:
            return jsonify({"error": "Reason code is required for CLOSED_LOST"}), 400
        lead.final_result = FinalResult.CLOSED_LOST
        lead.closed_lost_date = datetime.now(timezone.utc)
        note_text = f"❌ [CLOSED LOST Exit]\n• Reason: {reason_code}\n• Competitor: {data.get('competitor_name') or 'N/A'}\n• Approving Officer ID: {data.get('authorising_officer_id') or user_id}\n• Notes: {data.get('notes', 'No notes provided')}"

    elif target_stage == PipelineStage.NURTURE:
        follow_up_date = data.get('follow_up_date')
        campaign_name = data.get('campaign_name', 'General Reactivation')
        lead.final_result = FinalResult.NURTURE
        if follow_up_date:
            try:
                lead.next_action_deadline = parse_input_datetime(follow_up_date)
                lead.next_action_type = ActivityType.CALL
            except ValueError:
                pass
        note_text = f"🌱 [NURTURE Exit]\n• Reactivation Campaign: {campaign_name}\n• Scheduled Follow-up: {follow_up_date or 'TBD'}\n• Notes: {data.get('notes', 'Moved to nurture')}"

    elif target_stage == PipelineStage.BOUGHT_ELSEWHERE:
        lead.final_result = FinalResult.BOUGHT_ELSEWHERE
        note_text = f"⚠️ [BOUGHT ELSEWHERE Exit]\n• Competitor: {data.get('competitor_name') or 'Unknown'}\n• Notes: {data.get('notes', 'Bought elsewhere')}"

    elif target_stage == PipelineStage.INVALID:
        lead.final_result = FinalResult.INVALID
        note_text = f"🚫 [INVALID Lead Exit]\n• Reason: {data.get('notes', 'Wrong number / spam')}"

    else:
        lead.final_result = FinalResult.UNREACHABLE
        note_text = f"📵 [UNREACHABLE Exit]\n• Attempts logged: {data.get('attempts', 'Multiple attempts')}\n• Notes: {data.get('notes', 'No response')}"

    lead.pipeline_stage = target_stage
    lead.updated_at = datetime.now(timezone.utc)

    note = Note(
        opportunity_id=lead.id,
        contact_id=lead.contact_id,
        created_by_id=user_id,
        content=note_text
    )
    db.session.add(note)

    history = PipelineHistory(
        opportunity_id=lead.id,
        from_stage=PipelineStage[old_stage] if old_stage in PipelineStage.__members__ else None,
        to_stage=target_stage,
        changed_by_id=user_id,
        changed_at=datetime.now(timezone.utc),
        notes=note_text[:120]
    )
    db.session.add(history)

    audit = AuditLog(
        user_id=user_id,
        table_name='opportunities',
        record_id=lead.id,
        action='EXIT_STAGE',
        field_name='pipeline_stage',
        old_value=old_stage,
        new_value=exit_stage_str,
        activity_label=f"Exit: {exit_stage_str}"
    )
    db.session.add(audit)
    db.session.commit()

    return jsonify({"msg": f"Lead successfully routed to {exit_stage_str}", "lead": lead.to_dict()}), 200

@leads_bp.route('/<int:id>', methods=['DELETE'])
@jwt_required()
def delete_lead(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    
    if not _check_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403
    
    lead.is_deleted = True
    lead.deleted_at = datetime.now(timezone.utc)
    
    # Audit log lead deletion
    contact_name = lead.contact.full_name if lead.contact else "Unknown"
    audit = AuditLog(
        user_id=user_id,
        table_name='opportunities',
        record_id=lead.id,
        action='DELETE',
        field_name='is_deleted',
        old_value='False',
        new_value=f"Deleted Lead: {contact_name}"
    )
    db.session.add(audit)
    db.session.commit()
    return jsonify({"msg": "Lead deleted"})

@leads_bp.route('/<int:id>/star', methods=['PUT'])
@jwt_required()
def toggle_star(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403
    
    data = request.json
    lead.is_starred = data.get('is_starred', not lead.is_starred)
    db.session.commit()
    return jsonify(lead.to_dict())

@leads_bp.route('/<int:id>/temperature', methods=['PUT'])
@jwt_required()
def update_temperature(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403
    
    data = request.json or {}
    new_temp = str(data.get('temperature') or '').strip().upper()
    # Validate against the ADMIN-configured temperature options, not a
    # hardcoded enum. Leads already set to a removed value keep it.
    allowed = {o['value'] for o in get_temperature_options()}
    if new_temp not in allowed:
        return jsonify({"error": "Invalid temperature"}), 400
    lead.lead_temperature = new_temp

    db.session.commit()
    return jsonify(lead.to_dict())

@leads_bp.route('/<int:id>/calls/bulk-delete', methods=['POST'])
@jwt_required()
def bulk_delete_calls(id):
    claims = get_jwt()
    if not is_admin(claims.get('role')):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    call_ids = data.get('call_ids', [])
    
    if not call_ids:
        return jsonify({"error": "No call IDs provided"}), 400

    calls_to_delete = CallLog.query.filter(CallLog.id.in_(call_ids), CallLog.opportunity_id == id).all()
    
    for call in calls_to_delete:
        # Delete local file if it exists
        if call.recording_filename and not call.recording_filename.startswith('http'):
            try:
                recordings_dir = current_app.config.get('RECORDINGS_FOLDER', 'uploads/call record')
                # Try new local path
                local_path = os.path.join(recordings_dir, call.recording_filename)
                if os.path.exists(local_path):
                    os.remove(local_path)
                else:
                    # Try old local path
                    old_local_path = os.path.join(current_app.config.get('RECORDINGS_FOLDER', 'uploads/recordings'), call.recording_filename)
                    if os.path.exists(old_local_path):
                        os.remove(old_local_path)
            except Exception as e:
                current_app.logger.error(f"Failed to delete local recording: {e}")
                
        db.session.delete(call)

    db.session.commit()
    return jsonify({"message": f"{len(calls_to_delete)} call records deleted successfully"}), 200

@leads_bp.route('/<int:id>/calls', methods=['POST'])
@jwt_required()
def log_call(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403
    
    from app.utils.security import sanitize_input
    # Accept both JSON and multipart/form-data (form includes a file input)
    if request.content_type and 'application/json' in request.content_type:
        data = request.json or {}
        connected = data.get('connected', False)
        notes = sanitize_input(data.get('notes', ''))
        next_deadline = data.get('next_action_deadline')
    else:
        data = request.form
        connected = data.get('connected') == 'on'  # checkbox sends 'on' when checked
        notes = sanitize_input(data.get('notes', ''))
        next_deadline = data.get('next_action_deadline')
    outcome_val = None
    outcome_str = data.get('outcome')
    if outcome_str:
        try:
            outcome_val = ActivityOutcome[outcome_str]
        except KeyError:
            pass

    duration_val = None
    duration_str = data.get('duration_band')
    if duration_str:
        try:
            duration_val = DurationBand[duration_str]
        except KeyError:
            pass

    # Disposition activity-type aliases: the UI offers literal "Follow-up"
    # and "Client Visit". ActivityType has no FOLLOW_UP member (adding one
    # would need a production enum migration), so "Follow-up" is carried on
    # the Event itself (event_type, free text) and "Client Visit" maps to VISIT.
    _ACTIVITY_TYPE_ALIASES = {
        'follow-up': None, 'follow_up': None, 'followup': None,
        'client visit': ActivityType.VISIT, 'client_visit': ActivityType.VISIT,
    }
    next_action_type_val = None
    next_action_type_str = data.get('next_action_type')
    disposition_activity_type = (data.get('disposition_activity_type') or '').strip() or None
    if next_action_type_str:
        try:
            next_action_type_val = ActivityType[next_action_type_str]
        except KeyError:
            alias = _ACTIVITY_TYPE_ALIASES.get(str(next_action_type_str).strip().lower())
            if alias is not None:
                next_action_type_val = alias
            elif str(next_action_type_str).strip().lower() in _ACTIVITY_TYPE_ALIASES:
                next_action_type_val = None  # "Follow-up": kept on the Event, not the enum
            # Unknown values are ignored (previous behaviour).

    # Validation
    if connected:
        if not outcome_val:
            outcome_val = ActivityOutcome.CONNECTED
        if not duration_val:
            duration_val = DurationBand.ONE_TO_3MIN
    if not notes or len(notes.strip()) < 3:
        notes = "Call logged with recording" if request.files.get('recording_file') else "Call logged"

    activity_label = data.get('activity_label')
    if activity_label:
        activity_label = sanitize_input(activity_label)

    # Was this lead ever called before? Decides first-call SLA resolution.
    had_prior_call = CallLog.query.filter_by(opportunity_id=id).count() > 0

    # Parse the follow-up deadline once, so the CallLog, the lead and the
    # disposition Event all share the same datetime.
    deadline_dt = None
    if next_deadline:
        try:
            deadline_dt = parse_input_datetime(next_deadline)
        except ValueError:
            deadline_dt = None

    log = CallLog(
        opportunity_id=id,
        logged_by_id=user_id,
        connected=connected,
        notes=notes,
        call_type=data.get('call_type', 'OUTBOUND'),
        outcome=outcome_val,
        duration_band=duration_val,
        next_action_type=next_action_type_val,
        next_action_deadline=deadline_dt,
        activity_label=activity_label,
    )
    
    now_dt = datetime.now(timezone.utc)
    lead.last_activity_type = ActivityType.CALL
    if activity_label:
        lead.activity_label = activity_label
    if outcome_val:
        lead.last_activity_outcome = outcome_val
    if next_action_type_val:
        lead.next_action_type = next_action_type_val

    # Auto-update first_contact_date and last_contact_date
    if not lead.first_contact_date:
        lead.first_contact_date = now_dt
    lead.last_contact_date = now_dt
    
    if deadline_dt:
        lead.next_action_deadline = deadline_dt

    lead.last_activity_at = now_dt

    db.session.add(log)
    db.session.flush()

    # Disposition -> Event (same transaction as the CallLog): when a
    # follow-up date is given, create a persistent lead-linked Event for
    # that date/activity. It is editable/deletable via the existing
    # PUT/DELETE /api/events/<id> endpoints, and GET /api/events/
    # suppresses the duplicate virtual opp_ reminder for this lead+deadline.
    created_event = None
    if deadline_dt:
        from datetime import timedelta as _td
        event_activity = (
            disposition_activity_type
            or (next_action_type_val.value if next_action_type_val else None)
            or activity_label
            or "Follow-up"
        )
        contact_name_ev = lead.contact.full_name if lead.contact else "Lead"
        created_event = Event(
            title=f"{event_activity}: {contact_name_ev}",
            description=notes,
            event_type=event_activity,
            start_datetime=deadline_dt,
            end_datetime=deadline_dt + _td(minutes=30),
            # Follow-up reminders default to 30 min before the event, so the
            # owner gets an in-app notification and a calendar reminder entry.
            reminder_minutes=30,
            reminder_sent=False,
            created_by_id=user_id,
            lead_id=id,
            owner_id=lead.assigned_to_id or user_id,
        )
        db.session.add(created_event)
        db.session.flush()
    
    contact_name = lead.contact.full_name if lead.contact else "Unknown"
    audit = AuditLog(
        user_id=user_id,
        table_name='call_logs',
        record_id=log.id,
        action='INSERT',
        field_name='call',
        new_value=f"Logged Call (Connected: {connected}) for Lead: {contact_name}"
    )
    db.session.add(audit)
    db.session.commit()  # commit first so we have log.id for the filename

    # First call ever on this lead: resolve/cancel the SLA chain now, not
    # only when the pipeline stage later changes.
    if not had_prior_call:
        try:
            from app.tasks import cancel_sla_chain, _mark_sla_resolved
            cancel_sla_chain(id)
            _mark_sla_resolved(id)
        except Exception:
            pass  # SLA scheduler may be disabled in tests/dev; never fail the call log

    # ── Handle optional recording file upload ──────────────────────────────
    recording_url = None
    recording_file = request.files.get('recording_file')
    if recording_file and recording_file.filename:
        import uuid
        from werkzeug.utils import secure_filename
        from app.tasks import upload_recording_to_b2

        ext = os.path.splitext(secure_filename(recording_file.filename))[1]
        if not ext:
            ext = '.mp3'
        
        # Support audio and video formats
        allowed_recording_ext = {
            # Audio
            '.mp3', '.wav', '.ogg', '.m4a', '.aac', '.flac', '.wma', '.amr', '.weba',
            # Video
            '.mp4', '.webm', '.mkv', '.mov', '.avi', '.wmv', '.m4v', '.3gp'
        }
        if ext.lower() not in allowed_recording_ext:
            return jsonify({"error": "Invalid recording file type. Allowed formats: MP3, WAV, OGG, M4A, AAC, FLAC, AMR, MP4, WEBM, MKV, MOV, AVI."}), 400
            
        safe_name = f"call_{log.id}_{uuid.uuid4().hex[:8]}{ext}"
        recordings_dir = current_app.config.get('RECORDINGS_FOLDER', 'uploads/recordings')
        os.makedirs(recordings_dir, exist_ok=True)
        local_path = os.path.join(recordings_dir, safe_name)

        recording_file.save(local_path)
        log.recording_filename = safe_name
        db.session.commit()

        import urllib.parse
        recording_url = f"/uploads/recordings/{urllib.parse.quote(safe_name)}"
        upload_error = None

        from app.models import SystemSetting
        storage_strategy = SystemSetting.get('recording_storage_strategy', 'b2')

        if storage_strategy == 'b2':
            # Synchronous B2 upload
            from app.tasks import upload_recording_to_b2
            
            try:
                link = upload_recording_to_b2(local_path, safe_name)
                if link:
                    log.recording_filename = link
                    recording_url = link
                    db.session.commit()
            except Exception as e:
                upload_error = str(e)

        resp_data = {
            "id": log.id,
            "msg": "Call logged",
            "recording_url": recording_url,
            "event_id": created_event.id if created_event else None,
        }
        if upload_error:
            resp_data["upload_error"] = upload_error
            
        return jsonify(resp_data), 201

    # No recording file attached (the common case) — still return a valid
    # response. Previously this path fell through and returned None, which
    # made Flask raise "view function did not return a valid response" (500).
    return jsonify({"id": log.id, "msg": "Call logged", "recording_url": None,
                    "event_id": created_event.id if created_event else None}), 201

@leads_bp.route('/calls/<int:log_id>/status', methods=['GET'])
@jwt_required()
def get_call_log_status(log_id):
    from app.models import CallLog
    log = CallLog.query.get_or_404(log_id)
    return jsonify({"id": log.id, "recording_url": log.recording_filename})

@leads_bp.route('/<int:id>/appointments', methods=['GET'])
@jwt_required()
def get_lead_appointments(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), int(get_jwt_identity())):
        return jsonify({"error": "Access denied"}), 403
    appointments = Appointment.query.filter_by(opportunity_id=id, is_deleted=False).order_by(Appointment.appointment_datetime.asc()).all()
    return jsonify([a.to_dict() for a in appointments]), 200

@leads_bp.route('/<int:id>/appointments', methods=['POST'])
@leads_bp.route('/<int:id>/appointment', methods=['POST'])
@jwt_required()
def book_appointment(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403
    
    data = request.json or {}
    appt_dt_str = data.get('appointment_datetime')
    if not appt_dt_str:
        return jsonify({"error": "appointment_datetime is required"}), 400
    
    try:
        appt_dt = parse_input_datetime(appt_dt_str)
    except ValueError:
        return jsonify({"error": "Invalid datetime format"}), 400
    
    from app.utils.security import sanitize_input
    location = sanitize_input(data.get('location', ''))
    
    appt = Appointment(
        opportunity_id=id,
        contact_id=lead.contact_id,
        scheduled_by_id=user_id,
        appointment_datetime=appt_dt,
        location=location,
        status=AppointmentStatus.SCHEDULED
    )
    lead.pipeline_stage = PipelineStage.APPOINTMENT_SCHEDULED
    lead.appointment_status = AppointmentStatus.SCHEDULED
    
    db.session.add(appt)
    db.session.flush()
    
    contact_name = lead.contact.full_name if lead.contact else "Unknown"
    audit = AuditLog(
        user_id=user_id,
        table_name='appointments',
        record_id=appt.id,
        action='INSERT',
        field_name='appointment',
        new_value=f"Booked Appointment for Lead: {contact_name} at {appt.appointment_datetime.isoformat()}"
    )
    db.session.add(audit)
    # Record PipelineHistory
    old_stage = lead.pipeline_stage.value if lead.pipeline_stage else 'NEW'
    history = PipelineHistory(
        opportunity_id=lead.id,
        from_stage=PipelineStage[old_stage] if old_stage in PipelineStage.__members__ else None,
        to_stage=PipelineStage.APPOINTMENT_SCHEDULED,
        changed_by_id=user_id,
        changed_at=datetime.now(timezone.utc),
        notes=f"Appointment booked for {appt.appointment_datetime.isoformat()}"
    )
    db.session.add(history)

    db.session.commit()
    return jsonify({"id": appt.id, "msg": "Appointment booked"}), 201


@leads_bp.route('/appointments/<int:appt_id>/confirm', methods=['POST'])
@jwt_required()
def confirm_appointment(appt_id):
    appt = Appointment.query.get_or_404(appt_id)
    lead = Opportunity.query.get_or_404(appt.opportunity_id)
    user_id = int(get_jwt_identity())
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), user_id):
        return jsonify({"error": "Access denied"}), 403

    appt.status = AppointmentStatus.CONFIRMED
    appt.confirmed_at = datetime.now(timezone.utc)
    lead.appointment_status = AppointmentStatus.CONFIRMED
    lead.pipeline_stage = PipelineStage.APPOINTMENT_CONFIRMED

    history = PipelineHistory(
        opportunity_id=lead.id,
        from_stage=PipelineStage.APPOINTMENT_SCHEDULED,
        to_stage=PipelineStage.APPOINTMENT_CONFIRMED,
        changed_by_id=user_id,
        changed_at=datetime.now(timezone.utc),
        notes=f"Appointment #{appt.id} confirmed"
    )
    db.session.add(history)
    db.session.commit()
    return jsonify({"msg": "Appointment confirmed", "status": appt.status.value}), 200


@leads_bp.route('/appointments/<int:appt_id>/complete', methods=['POST'])
@jwt_required()
def complete_appointment(appt_id):
    appt = Appointment.query.get_or_404(appt_id)
    lead = Opportunity.query.get_or_404(appt.opportunity_id)
    user_id = int(get_jwt_identity())
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), user_id):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    appt.status = AppointmentStatus.COMPLETED
    appt.completed_at = datetime.now(timezone.utc)
    lead.appointment_status = AppointmentStatus.COMPLETED
    lead.pipeline_stage = PipelineStage.VISIT_COMPLETED
    if not lead.visit_date:
        lead.visit_date = datetime.now(timezone.utc)

    if data.get('debrief_notes'):
        appt.debrief_submitted = True
        appt.debrief_notes = data['debrief_notes']

    history = PipelineHistory(
        opportunity_id=lead.id,
        from_stage=PipelineStage.APPOINTMENT_CONFIRMED,
        to_stage=PipelineStage.VISIT_COMPLETED,
        changed_by_id=user_id,
        changed_at=datetime.now(timezone.utc),
        notes=f"Visit completed for appointment #{appt.id}"
    )
    db.session.add(history)
    db.session.commit()
    return jsonify({"msg": "Appointment completed", "status": appt.status.value}), 200


@leads_bp.route('/appointments/<int:appt_id>/no-show', methods=['POST'])
@jwt_required()
def noshow_appointment(appt_id):
    appt = Appointment.query.get_or_404(appt_id)
    lead = Opportunity.query.get_or_404(appt.opportunity_id)
    user_id = int(get_jwt_identity())
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), user_id):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    appt.status = AppointmentStatus.NO_SHOW
    appt.no_show_reason = data.get('reason', 'Client did not attend')
    lead.appointment_status = AppointmentStatus.NO_SHOW

    db.session.commit()
    return jsonify({"msg": "Appointment marked as no-show", "status": appt.status.value}), 200


@leads_bp.route('/appointments/<int:appt_id>/reschedule', methods=['POST'])
@jwt_required()
def reschedule_appointment(appt_id):
    appt = Appointment.query.get_or_404(appt_id)
    lead = Opportunity.query.get_or_404(appt.opportunity_id)
    user_id = int(get_jwt_identity())
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), user_id):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    new_dt_str = data.get('appointment_datetime')
    if not new_dt_str:
        return jsonify({"error": "new appointment_datetime is required"}), 400

    try:
        new_dt = parse_input_datetime(new_dt_str)
    except ValueError:
        return jsonify({"error": "Invalid datetime format"}), 400

    appt.status = AppointmentStatus.RESCHEDULED

    # Create new appointment linked via rescheduled_from_id
    new_appt = Appointment(
        opportunity_id=lead.id,
        contact_id=lead.contact_id,
        scheduled_by_id=user_id,
        appointment_datetime=new_dt,
        location=data.get('location', appt.location),
        status=AppointmentStatus.SCHEDULED,
        rescheduled_from_id=appt.id
    )
    db.session.add(new_appt)
    lead.pipeline_stage = PipelineStage.APPOINTMENT_SCHEDULED
    lead.appointment_status = AppointmentStatus.SCHEDULED

    history = PipelineHistory(
        opportunity_id=lead.id,
        from_stage=PipelineStage.APPOINTMENT_SCHEDULED,
        to_stage=PipelineStage.APPOINTMENT_SCHEDULED,
        changed_by_id=user_id,
        changed_at=datetime.now(timezone.utc),
        notes=f"Appointment rescheduled from #{appt.id} to {new_dt.isoformat()}"
    )
    db.session.add(history)
    db.session.commit()
    return jsonify({"id": new_appt.id, "msg": "Appointment rescheduled successfully"}), 201


@leads_bp.route('/appointments/<int:appt_id>/debrief', methods=['POST'])
@jwt_required()
def debrief_appointment(appt_id):
    appt = Appointment.query.get_or_404(appt_id)
    lead = Opportunity.query.get_or_404(appt.opportunity_id)
    user_id = int(get_jwt_identity())
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), user_id):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    notes = data.get('notes')
    if not notes:
        return jsonify({"error": "Debrief notes are required"}), 400

    # Architecture Fix 4: Debrief only unlocks when appointment is COMPLETED
    if appt.status != AppointmentStatus.COMPLETED:
        if data.get('mark_completed', True):
            appt.status = AppointmentStatus.COMPLETED
            appt.completed_at = datetime.now(timezone.utc)
        else:
            return jsonify({"error": "Post-visit debrief only unlocks when appointment_status = COMPLETED"}), 400

    appt.debrief_submitted = True
    appt.debrief_notes = notes

    # M-08: Principal objection logging during debrief
    principal_obj = data.get('principal_objection')
    if principal_obj:
        try:
            cat = ObjectionCategory[principal_obj] if principal_obj in ObjectionCategory.__members__ else ObjectionCategory.OTHER
            intensity_val = 3
            int_str = str(data.get('objection_intensity', 'Medium')).upper()
            if int_str in ('1', 'LOW'): intensity_val = 1
            elif int_str in ('2', 'MEDIUM'): intensity_val = 2
            elif int_str in ('3', 'HIGH'): intensity_val = 3

            objection = Objection(
                opportunity_id=lead.id,
                logged_by_id=user_id,
                category=cat,
                specific_objection=data.get('specific_objection', f"Debrief objection: {principal_obj}"),
                competitor_name=data.get('competitor_name'),
                intensity=intensity_val,
                is_principal=True,
                executive_response=data.get('executive_response'),
                handling_notes=data.get('handling_notes', notes)
            )
            db.session.add(objection)
        except Exception as obj_err:
            current_app.logger.warning(f"Debrief objection logging note: {obj_err}")

    # Mandatory next action update (M-06)
    if data.get('next_action_type'):
        try:
            lead.next_action_type = ActivityType[data['next_action_type'].upper()]
        except KeyError:
            pass
    if data.get('next_action_deadline'):
        try:
            lead.next_action_deadline = parse_input_datetime(data['next_action_deadline'])
        except ValueError:
            pass

    # Update Lead status & activity (Fix 1)
    lead.last_activity_type = ActivityType.VISIT
    lead.last_activity_outcome = ActivityOutcome.CONNECTED
    lead.last_activity_at = datetime.now(timezone.utc)
    lead.appointment_status = AppointmentStatus.COMPLETED
    
    old_stage = lead.pipeline_stage.value if lead.pipeline_stage else 'NEW'
    lead.pipeline_stage = PipelineStage.VISIT_COMPLETED
    lead.visit_date = datetime.now(timezone.utc)

    history = PipelineHistory(
        opportunity_id=lead.id,
        from_stage=PipelineStage[old_stage] if old_stage in PipelineStage.__members__ else None,
        to_stage=PipelineStage.VISIT_COMPLETED,
        changed_by_id=user_id,
        changed_at=datetime.now(timezone.utc),
        notes=f"Post-visit debrief completed for appointment #{appt.id}: {notes[:100]}"
    )
    db.session.add(history)

    audit = AuditLog(
        user_id=user_id,
        table_name='appointments',
        record_id=appt.id,
        action='DEBRIEF',
        activity_label='Post-Visit Debrief',
        new_value=f"Debrief submitted for appt #{appt.id}"
    )
    db.session.add(audit)
    db.session.commit()

    return jsonify({"msg": "Post-visit debrief submitted successfully", "pipeline_stage": "VISIT_COMPLETED"}), 200

@leads_bp.route('/<int:id>/notes', methods=['POST'])
@jwt_required()
def add_note(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403
    
    data = request.json or {}
    if not data.get('text'):
        return jsonify({"error": "Note text is required"}), 400
    
    from app.utils.security import sanitize_input
    text = sanitize_input(data.get('text'))
    
    note = Note(
        opportunity_id=id,
        created_by_id=user_id,
        content=text,
        is_private=False
    )
    from app.models import ActivityType
    lead.last_activity_type = ActivityType.NOTE
    lead.last_activity_at = datetime.now(timezone.utc)
    db.session.add(note)
    db.session.flush()
    
    contact_name = lead.contact.full_name if lead.contact else "Unknown"
    audit = AuditLog(
        user_id=user_id,
        table_name='notes',
        record_id=note.id,
        action='INSERT',
        field_name='content',
        new_value=f"Added Activity Note: '{note.content[:40]}...' for Lead: {contact_name}"
    )
    db.session.add(audit)
    db.session.commit()
    return jsonify({"id": note.id, "msg": "Note added"}), 201

@leads_bp.route('/bulk-assign', methods=['POST'])
@jwt_required()
def bulk_assign_leads():
    current_user_id = int(get_jwt_identity())
    role = get_jwt().get('role')
    if role not in ('ADMIN', 'MANAGER'):
        return jsonify({"error": "Manager or Admin access required"}), 403

    data = request.get_json()
    lead_ids = data.get('lead_ids', [])
    owner_id = data.get('owner_id')
    
    if not lead_ids:
        return jsonify({"error": "lead_ids is required"}), 400

    leads = Opportunity.query.filter(Opportunity.id.in_(lead_ids)).all()
    if not leads:
        return jsonify({"error": "No valid leads found"}), 404
        
    owner = db.session.query(User).get(owner_id) if owner_id else None
    owner_name = owner.full_name if owner else "Unassigned"

    newly_assigned = []
    for lead in leads:
        old_owner = lead.assigned_to_id
        lead.assigned_to_id = owner_id if owner_id else None

        # Add Audit log
        contact_name = lead.contact.full_name if lead.contact else "Unknown"
        audit = AuditLog(
            user_id=current_user_id,
            table_name='opportunities',
            record_id=lead.id,
            action='UPDATE',
            field_name='assigned_to_id',
            old_value=str(old_owner) if old_owner else "None",
            new_value=str(owner_id) if owner_id else "None"
        )
        db.session.add(audit)
        if owner is not None and old_owner != owner_id:
            newly_assigned.append((lead.id, contact_name))

    db.session.commit()

    # Deploy 34: notify the new owner (in-app + FCM push) for every lead
    # whose owner actually changed — never when an admin assigns leads
    # to themself. Failure-isolated.
    if owner is not None and owner_id != current_user_id:
        try:
            from app.push import notify_lead_assignment
            for lead_id, contact_name in newly_assigned:
                notify_lead_assignment(
                    owner, lead_id,
                    "Lead assigned to you",
                    f"Lead assigned to you: {contact_name}.",
                )
        except Exception:
            pass
    return jsonify({"msg": f"Successfully assigned {len(leads)} leads to {owner_name}."}), 200
# ── Assignment rule (persisted, manager-settable) ─────────────────────────
# auto_assign_mode (SystemSetting): 'lowest_count' (default) or 'round_robin'.
# Both modes are schedule-aware and respect max_lead_capacity; see
# assign_lead_owner_auto() in app/tasks.py for the full documented rule.
@leads_bp.route('/assignment-rule', methods=['GET', 'PUT'])
@jwt_required()
def assignment_rule():
    from app.models import SystemSetting
    role = get_jwt().get('role')
    if role not in ('ADMIN', 'MANAGER'):
        return jsonify({"error": "Manager or Admin access required"}), 403
    if request.method == 'GET':
        return jsonify({
            "auto_assign_mode": SystemSetting.get('auto_assign_mode', 'lowest_count'),
            "modes": ["lowest_count", "round_robin"],
        }), 200
    data = request.get_json() or {}
    mode = data.get('auto_assign_mode')
    if mode not in ('lowest_count', 'round_robin'):
        return jsonify({"error": "auto_assign_mode must be 'lowest_count' or 'round_robin'"}), 400
    SystemSetting.set('auto_assign_mode', mode, 'Auto-assignment rule for incoming leads')
    db.session.commit()
    return jsonify({"auto_assign_mode": mode}), 200


# ── Reservations (Module M-10) ───────────────────────────────────────────────
@leads_bp.route('/reservations', methods=['GET'])
@jwt_required()
def get_all_reservations():
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())

    query = Reservation.query.filter_by(is_deleted=False)
    if not is_admin(role):
        query = query.join(Opportunity, Reservation.opportunity_id == Opportunity.id)\
                     .filter(Opportunity.assigned_to_id == user_id)

    reservations = query.order_by(Reservation.created_at.desc()).all()
    results = []
    for r in reservations:
        d = r.to_dict()
        contact = Contact.query.get(r.contact_id)
        project = Project.query.get(r.project_id) if r.project_id else None
        officer = User.query.get(r.approving_officer_id) if r.approving_officer_id else None
        d['customer_name'] = contact.full_name if contact else f"Lead #{r.opportunity_id}"
        d['customer_phone'] = contact.phone_raw if contact else ""
        d['project_name'] = project.name if project else "N/A"
        d['approving_officer_name'] = officer.full_name if officer else "Admin"
        results.append(d)
    return jsonify(results), 200

@leads_bp.route('/<int:id>/reservations', methods=['GET'])
@jwt_required()
def get_lead_reservations(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), int(get_jwt_identity())):
        return jsonify({"error": "Access denied"}), 403
    reservations = Reservation.query.filter_by(opportunity_id=id, is_deleted=False).all()
    return jsonify([r.to_dict() for r in reservations]), 200

@leads_bp.route('/<int:id>/reservations', methods=['POST'])
@jwt_required()
def create_reservation(id):
    lead = Opportunity.query.get_or_404(id)
    user_id = int(get_jwt_identity())
    claims = get_jwt()
    role = claims.get('role')
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    unit_reference = data.get('unit_reference')
    booking_amount = data.get('booking_amount')
    receipt_number = data.get('receipt_number')
    payment_method_str = data.get('payment_method', 'BANK_TRANSFER')
    plot_id = data.get('plot_id')

    if not unit_reference or not booking_amount or not receipt_number:
        return jsonify({"error": "unit_reference, booking_amount, and receipt_number are required"}), 400

    existing_receipt = Reservation.query.filter_by(receipt_number=receipt_number).first()
    if existing_receipt:
        return jsonify({"error": "Receipt number must be unique"}), 400

    if plot_id:
        plot = Plot.query.filter_by(id=plot_id, is_deleted=False).first()
        if plot:
            if plot.status in (PlotStatus.RESERVED, PlotStatus.BOOKED, PlotStatus.SOLD):
                return jsonify({"error": f"Plot is already {plot.status.value}"}), 400
            plot.status = PlotStatus.RESERVED

    try:
        payment_method = PaymentMethod[payment_method_str]
    except KeyError:
        payment_method = PaymentMethod.BANK_TRANSFER

    reservation = Reservation(
        opportunity_id=lead.id,
        contact_id=lead.contact_id,
        project_id=data.get('project_id', lead.project_id),
        plot_id=plot_id,
        unit_reference=unit_reference,
        booking_amount=booking_amount,
        currency=data.get('currency', 'BDT'),
        receipt_number=receipt_number,
        payment_method=payment_method,
        approving_officer_id=user_id,
        approved_at=datetime.now(timezone.utc),
        notes=data.get('notes')
    )
    db.session.add(reservation)

    old_stage = lead.pipeline_stage.value if lead.pipeline_stage else 'NEW'
    lead.pipeline_stage = PipelineStage.RESERVATION_RECEIVED
    if not lead.booking_date:
        lead.booking_date = datetime.now(timezone.utc)

    history = PipelineHistory(
        opportunity_id=lead.id,
        from_stage=PipelineStage[old_stage] if old_stage in PipelineStage.__members__ else None,
        to_stage=PipelineStage.RESERVATION_RECEIVED,
        changed_by_id=user_id,
        changed_at=datetime.now(timezone.utc),
        notes=f"Reservation created (Receipt: {receipt_number})"
    )
    db.session.add(history)
    db.session.commit()
    return jsonify(reservation.to_dict()), 201


# ── M-08: Objection Tracking & Intelligence ────────────────────────────────
@leads_bp.route('/<int:id>/objections', methods=['GET'])
@jwt_required()
def get_lead_objections(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), int(get_jwt_identity())):
        return jsonify({"error": "Access denied"}), 403

    objections = Objection.query.filter_by(opportunity_id=id).order_by(Objection.created_at.desc()).all()
    return jsonify([o.to_dict() for o in objections]), 200


@leads_bp.route('/<int:id>/objections', methods=['POST'])
@jwt_required()
def add_lead_objection(id):
    lead = Opportunity.query.get_or_404(id)
    user_id = int(get_jwt_identity())
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), user_id):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    category_str = data.get('category')
    if not category_str:
        return jsonify({"error": "Objection category is required"}), 400

    try:
        category = ObjectionCategory[category_str] if category_str in ObjectionCategory.__members__ else ObjectionCategory.OTHER
    except KeyError:
        category = ObjectionCategory.OTHER

    intensity_val = int(data.get('intensity', 3))
    is_principal = bool(data.get('is_principal', False))

    obj = Objection(
        opportunity_id=lead.id,
        logged_by_id=user_id,
        category=category,
        specific_objection=data.get('specific_objection', category_str),
        competitor_name=data.get('competitor_name'),
        intensity=intensity_val,
        is_principal=is_principal,
        executive_response=data.get('executive_response'),
        handling_notes=data.get('handling_notes')
    )
    db.session.add(obj)
    db.session.commit()

    return jsonify(obj.to_dict()), 201


# ── Installments ───────────────────────────────────────────────────────────────
@leads_bp.route('/reservations/<int:res_id>/installments', methods=['GET'])
@jwt_required()
def get_installments(res_id):
    reservation = Reservation.query.get_or_404(res_id)
    installments = Installment.query.filter_by(reservation_id=res_id, is_deleted=False).order_by(Installment.installment_number.asc()).all()
    return jsonify([i.to_dict() for i in installments]), 200

@leads_bp.route('/reservations/<int:res_id>/installments', methods=['POST'])
@jwt_required()
def create_installment(res_id):
    reservation = Reservation.query.get_or_404(res_id)
    claims = get_jwt()
    if not is_admin(claims.get('role')):
        return jsonify({"error": "Admin access required"}), 403

    data = request.get_json() or {}
    if not data.get('installment_number') or not data.get('amount') or not data.get('due_date'):
        return jsonify({"error": "installment_number, amount, and due_date are required"}), 400

    installment = Installment(
        reservation_id=res_id,
        opportunity_id=reservation.opportunity_id,
        installment_number=data['installment_number'],
        title=data.get('title', f"Installment #{data['installment_number']}"),
        amount=data['amount'],
        due_date=datetime.fromisoformat(data['due_date']).date(),
        status=InstallmentStatus.PENDING,
        notes=data.get('notes')
    )
    db.session.add(installment)
    db.session.commit()
    return jsonify(installment.to_dict()), 201

@leads_bp.route('/installments/<int:inst_id>/pay', methods=['POST'])
@jwt_required()
def pay_installment(inst_id):
    installment = Installment.query.get_or_404(inst_id)
    user_id = int(get_jwt_identity())
    data = request.get_json() or {}

    paid_amount = data.get('paid_amount', installment.amount)
    payment_method_str = data.get('payment_method', 'BANK_TRANSFER')
    try:
        pm = PaymentMethod[payment_method_str]
    except KeyError:
        pm = PaymentMethod.BANK_TRANSFER

    installment.paid_amount = paid_amount
    installment.paid_at = datetime.now(timezone.utc)
    installment.payment_method = pm
    installment.receipt_number = data.get('receipt_number')
    installment.status = InstallmentStatus.PAID
    installment.recorded_by_id = user_id
    if data.get('notes'):
        installment.notes = data['notes']

    db.session.commit()
    return jsonify(installment.to_dict()), 200


# ── Cancellation Requests ──────────────────────────────────────────────────────
@leads_bp.route('/reservations/<int:res_id>/cancellations', methods=['POST'])
@jwt_required()
def request_cancellation(res_id):
    reservation = Reservation.query.get_or_404(res_id)
    user_id = int(get_jwt_identity())
    data = request.get_json() or {}

    if not data.get('reason'):
        return jsonify({"error": "Cancellation reason is required"}), 400

    cancellation = CancellationRequest(
        reservation_id=res_id,
        opportunity_id=reservation.opportunity_id,
        reason=data['reason'],
        refund_amount_requested=data.get('refund_amount_requested'),
        requested_by_id=user_id,
        status=CancellationStatus.PENDING
    )
    db.session.add(cancellation)
    db.session.commit()
    return jsonify(cancellation.to_dict()), 201

@leads_bp.route('/cancellations/<int:cancel_id>/review', methods=['POST'])
@jwt_required()
def review_cancellation(cancel_id):
    claims = get_jwt()
    if not is_admin(claims.get('role')):
        return jsonify({"error": "Admin/Manager access required to review cancellation"}), 403

    cancellation = CancellationRequest.query.get_or_404(cancel_id)
    user_id = int(get_jwt_identity())
    data = request.get_json() or {}
    decision = data.get('decision') # APPROVED or REJECTED

    if decision not in ('APPROVED', 'REJECTED'):
        return jsonify({"error": "decision must be APPROVED or REJECTED"}), 400

    cancellation.status = CancellationStatus[decision]
    cancellation.reviewed_by_id = user_id
    cancellation.reviewed_at = datetime.now(timezone.utc)
    cancellation.review_notes = data.get('review_notes')

    if decision == 'APPROVED':
        cancellation.refund_amount_approved = data.get('refund_amount_approved', cancellation.refund_amount_requested)
        # Release plot if attached
        reservation = cancellation.reservation
        if reservation and reservation.plot_id:
            plot = Plot.query.get(reservation.plot_id)
            if plot:
                plot.status = PlotStatus.AVAILABLE

    db.session.commit()
    return jsonify(cancellation.to_dict()), 200


# ── Objections ────────────────────────────────────────────────────────────────
@leads_bp.route('/<int:id>/objections', methods=['GET'])
@jwt_required()
def get_objections(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), int(get_jwt_identity())):
        return jsonify({"error": "Access denied"}), 403
    objections = Objection.query.filter_by(opportunity_id=id).order_by(Objection.created_at.desc()).all()
    return jsonify([{
        "id": o.id,
        "opportunity_id": o.opportunity_id,
        "category": o.category.value if o.category else None,
        "specific_objection": o.specific_objection,
        "competitor_name": o.competitor_name,
        "intensity": o.intensity,
        "is_principal": o.is_principal,
        "reactivation_eligible": o.reactivation_eligible,
        "handling_notes": o.handling_notes,
        "executive_response": o.executive_response,
        "resolved": o.resolved,
        "created_at": o.created_at.isoformat() if o.created_at else None
    } for o in objections]), 200

@leads_bp.route('/<int:id>/objections', methods=['POST'])
@jwt_required()
def add_objection(id):
    lead = Opportunity.query.get_or_404(id)
    user_id = int(get_jwt_identity())
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), user_id):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    category_str = data.get('category')
    specific_objection = data.get('specific_objection')

    if not category_str or not specific_objection:
        return jsonify({"error": "category and specific_objection are required"}), 400

    try:
        cat = ObjectionCategory[category_str]
    except KeyError:
        return jsonify({"error": "Invalid objection category"}), 400

    objection = Objection(
        opportunity_id=lead.id,
        logged_by_id=user_id,
        category=cat,
        specific_objection=specific_objection,
        competitor_name=data.get('competitor_name'),
        intensity=data.get('intensity', 3),
        is_principal=data.get('is_principal', True),
        reactivation_eligible=data.get('reactivation_eligible', False),
        handling_notes=data.get('handling_notes'),
        executive_response=data.get('executive_response'),
        resolved=data.get('resolved', False)
    )
    db.session.add(objection)
    db.session.commit()
    return jsonify({"id": objection.id, "msg": "Objection logged successfully"}), 201

@leads_bp.route('/objections/<int:obj_id>', methods=['PUT'])
@jwt_required()
def update_objection(obj_id):
    objection = Objection.query.get_or_404(obj_id)
    lead = Opportunity.query.get_or_404(objection.opportunity_id)
    user_id = int(get_jwt_identity())
    claims = get_jwt()
    if not _ensure_lead_access(lead, claims.get('role'), user_id):
        return jsonify({"error": "Access denied"}), 403

    data = request.get_json() or {}
    if 'resolved' in data:
        objection.resolved = bool(data['resolved'])
    if 'handling_notes' in data:
        objection.handling_notes = data['handling_notes']
    if 'executive_response' in data:
        objection.executive_response = data['executive_response']
    if 'intensity' in data:
        objection.intensity = data['intensity']
    if 'reactivation_eligible' in data:
        objection.reactivation_eligible = bool(data['reactivation_eligible'])

    db.session.commit()
    return jsonify({"msg": "Objection updated successfully"}), 200


# ── Single-Lead Reassignment (Manager / Admin) ─────────────────────────────────
@leads_bp.route('/<int:id>/reassign', methods=['PUT'])
@jwt_required()
def reassign_lead(id):
    claims = get_jwt()
    role = claims.get('role')
    current_user_id = int(get_jwt_identity())
    if role not in ('MANAGER', 'GM', 'CEO', 'ADMIN'):
        return jsonify({"error": "Manager or higher role required"}), 403

    lead = Opportunity.query.get_or_404(id)
    data = request.get_json() or {}
    new_owner_id = data.get('assigned_to_id')
    reason = data.get('reason', 'Manager reassignment')

    new_owner = User.query.get(new_owner_id) if new_owner_id else None
    if new_owner_id and not new_owner:
        return jsonify({"error": "Target user not found"}), 404

    old_owner_id = lead.assigned_to_id
    lead.assigned_to_id = new_owner_id
    lead.assigned_by_id = current_user_id
    lead.assigned_date = datetime.now(timezone.utc)

    audit = AuditLog(
        user_id=current_user_id,
        table_name='opportunities',
        record_id=lead.id,
        action='UPDATE',
        field_name='assigned_to_id',
        old_value=str(old_owner_id) if old_owner_id else "None",
        new_value=str(new_owner_id) if new_owner_id else "None"
    )
    db.session.add(audit)
    db.session.commit()

    # Deploy 34: tell the new owner (in-app + FCM push) when a lead is
    # handed to someone other than the previous owner — never when an
    # admin assigns a lead to themself. Failure-isolated.
    if new_owner is not None and new_owner_id != old_owner_id \
            and new_owner_id != current_user_id:
        try:
            from app.push import notify_lead_assignment
            contact_name = lead.contact.full_name if lead.contact else "Unknown"
            notify_lead_assignment(
                new_owner, lead.id,
                "Lead assigned to you",
                f"Lead assigned to you: {contact_name}.",
            )
        except Exception:
            pass
    return jsonify({"msg": f"Lead reassigned to {new_owner.full_name if new_owner else 'Unassigned'}"}), 200


# ── Coaching Logs (Manager+ only) ─────────────────────────────────────────────
@leads_bp.route('/coaching', methods=['GET'])
@jwt_required()
def get_coaching_logs():
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    if role in ('MANAGER', 'GM', 'CEO', 'ADMIN'):
        logs = CoachingLog.query.order_by(CoachingLog.created_at.desc()).all()
    else:
        logs = CoachingLog.query.filter_by(executive_id=user_id).order_by(CoachingLog.created_at.desc()).all()
    return jsonify([l.to_dict() for l in logs]), 200

@leads_bp.route('/coaching', methods=['POST'])
@jwt_required()
def create_coaching_log():
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    if role not in ('MANAGER', 'GM', 'CEO', 'ADMIN'):
        return jsonify({"error": "Manager or higher role required"}), 403

    data = request.get_json() or {}
    executive_id = data.get('executive_id')
    if not executive_id:
        return jsonify({"error": "executive_id is required"}), 400

    coaching = CoachingLog(
        manager_id=user_id,
        executive_id=executive_id,
        call_log_id=data.get('call_log_id'),
        opportunity_id=data.get('opportunity_id'),
        score=data.get('score'),
        strengths=data.get('strengths'),
        areas_for_improvement=data.get('areas_for_improvement'),
        action_items=data.get('action_items'),
        session_date=datetime.fromisoformat(data['session_date']) if data.get('session_date') else datetime.now(timezone.utc)
    )
    db.session.add(coaching)
    db.session.commit()
    return jsonify(coaching.to_dict()), 201


# ---------------------------------------------------------------------------
# Real-Time Lead Duplicate Detection API
# ---------------------------------------------------------------------------

@leads_bp.route('/check-duplicate', methods=['GET', 'POST'])
@jwt_required()
def check_lead_duplicate():
    """
    Check if a contact or active opportunity already exists with the given phone or email.
    Used for real-time frontend duplicate alerts and prevention.
    """
    from app.utils.phone import find_existing_contact
    body = request.get_json(silent=True) or {}
    phone = request.args.get('phone') or body.get('phone')
    email = request.args.get('email') or body.get('email')

    if not phone and not email:
        return jsonify({"is_duplicate": False, "match": None})

    contact = find_existing_contact(phone=phone, email=email)

    if not contact:
        return jsonify({"is_duplicate": False, "match": None})

    terminal_stages = ['SOLD', 'CLOSED_LOST', 'INVALID', 'BOUGHT_ELSEWHERE', 'UNREACHABLE']
    active_opp = Opportunity.query.filter_by(
        contact_id=contact.id,
        is_deleted=False
    ).filter(~Opportunity.pipeline_stage.in_(terminal_stages)).order_by(Opportunity.created_at.desc()).first()

    assigned_owner_name = "Unassigned"
    if active_opp and active_opp.assigned_to:
        assigned_owner_name = active_opp.assigned_to.full_name or active_opp.assigned_to.email

    stage_val = None
    if active_opp:
        raw_stage = active_opp.pipeline_stage
        stage_val = raw_stage.value if hasattr(raw_stage, 'value') else str(raw_stage)

    return jsonify({
        "is_duplicate": True,
        "contact_id": contact.id,
        "contact_name": contact.full_name,
        "phone": clean_phone_str(contact.phone_raw),
        "email": contact.email,
        "has_active_lead": bool(active_opp),
        "opportunity_id": active_opp.id if active_opp else None,
        "assigned_to": assigned_owner_name,
        "stage": stage_val,
        "message": (
            f"Lead already exists: {contact.full_name} (Assigned: {assigned_owner_name} | Stage: {stage_val})"
            if active_opp else
            f"Existing contact found: {contact.full_name}"
        )
    })


# ---------------------------------------------------------------------------
# Lead Questionnaire (Dynamic Meta / Custom Lead Questions)
# ---------------------------------------------------------------------------

@leads_bp.route('/<int:id>/questionnaire', methods=['GET'])
@jwt_required()
def get_lead_questionnaire(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403

    from app.models import LeadQuestionnaireQuestion
    questions = LeadQuestionnaireQuestion.query.filter_by(is_active=True).order_by(LeadQuestionnaireQuestion.order_index.asc()).all()
    if not questions:
        LeadQuestionnaireQuestion.seed_defaults()
        questions = LeadQuestionnaireQuestion.query.filter_by(is_active=True).order_by(LeadQuestionnaireQuestion.order_index.asc()).all()

    answers = dict(lead.questionnaire_answers or {})
    contact = lead.contact
    if contact:
        if not answers.get('profession') and contact.profession:
            answers['profession'] = contact.profession
        if not answers.get('service_type') and (contact.service_type or lead.service_type):
            answers['service_type'] = contact.service_type or lead.service_type

    items = []
    seen = set()
    for q in questions:
        seen.add(q.question_key)
        val = answers.get(q.question_key, "")
        items.append({
            "key": q.question_key,
            "question_key": q.question_key,
            "text": q.question_text,
            "question_text": q.question_text,
            "field_type": q.field_type or "text",
            "question_type": (q.field_type or "text").upper(),
            "options": q.options or [],
            "value": str(val) if val is not None else "",
            "is_required": q.is_required
        })

    for k, v in answers.items():
        if k not in seen:
            items.append({
                "key": k,
                "question_key": k,
                "text": k.replace('_', ' ').title(),
                "question_text": k.replace('_', ' ').title(),
                "field_type": "text",
                "question_type": "TEXT",
                "options": [],
                "value": str(v) if v is not None else "",
                "is_required": False
            })

    return jsonify({
        "lead_id": lead.id,
        "answers": answers,
        "questions": items
    })


@leads_bp.route('/<int:id>/questionnaire', methods=['PUT'])
@jwt_required()
def update_lead_questionnaire(id):
    lead = Opportunity.query.get_or_404(id)
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    if not _ensure_lead_access(lead, role, user_id):
        return jsonify({"error": "Access denied"}), 403

    data = request.json or {}
    new_answers = data.get('answers', data)

    if not isinstance(new_answers, dict):
        return jsonify({"error": "Answers must be a JSON object"}), 400

    cur_answers = dict(lead.questionnaire_answers or {})
    cur_answers.update(new_answers)
    lead.questionnaire_answers = cur_answers

    # Synchronize top-level contact/opportunity fields
    if 'profession' in new_answers and lead.contact:
        lead.contact.profession = str(new_answers['profession']).strip()
    if 'service_type' in new_answers:
        lead.service_type = str(new_answers['service_type']).strip()
        if lead.contact:
            lead.contact.service_type = str(new_answers['service_type']).strip()

    audit = AuditLog(
        user_id=user_id,
        table_name='opportunities',
        record_id=lead.id,
        action='UPDATE',
        field_name='questionnaire_answers',
        new_value=f"Updated questionnaire answers ({len(new_answers)} fields)"
    )
    db.session.add(audit)
    db.session.commit()

    return jsonify({
        "status": "success",
        "lead_id": lead.id,
        "answers": lead.questionnaire_answers
    }), 200


# ---------------------------------------------------------------------------
# Automated Status Update Trigger (Scheduled / Time-Based)
# ---------------------------------------------------------------------------

@leads_bp.route('/auto-update-stages', methods=['POST'])
@jwt_required()
def trigger_stage_auto_updates():
    from app.tasks import auto_update_scheduled_lead_statuses
    stats = auto_update_scheduled_lead_statuses(current_app)
    return jsonify({
        "status": "success",
        "message": "Scheduled lead pipeline stages & deadlines successfully refreshed",
        "stats": stats
    }), 200


# ---------------------------------------------------------------------------
# Lead Import & Automatic Duplicate Detection
# ---------------------------------------------------------------------------

@leads_bp.route('/import/template', methods=['GET'])
def download_import_template():
    import io
    import csv
    from flask import Response

    headers = [
        "Full Name", "Phone Number", "Email", "Profession",
        "Service Type", "Project Name", "Budget Range", "Source", "Notes"
    ]
    sample_rows = [
        ["Shahadat Hossain", "01711223344", "shahadat@example.com", "Business Owner", "Residential Plot", "Green Valley City", "50-70 Lakhs", "Facebook Ad", "Interested in 5 Katha south facing plot"],
        ["Dr. Nasrin Akter", "01819556677", "nasrin@example.com", "Doctor", "Villa / Duplex Plot", "Lake View City", "1.2 - 2 Crore", "Referral", "Looking for lakeside facing corner plot"]
    ]

    si = io.StringIO()
    cw = csv.writer(si)
    cw.writerow(headers)
    cw.writerows(sample_rows)

    return Response(
        si.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment;filename=leads_import_template.csv"}
    )


# ---------------------------------------------------------------------------
# Import parsing helpers (shared by /import and /import/preview).
# Single consolidated import handler lives below; the old second
# POST /api/leads/import handler (import_leads_csv, CSV-only, assigned every
# lead to the uploader) was removed — it shadowed/competed with this one.
# ---------------------------------------------------------------------------
IMPORT_FIELDS = ['full_name', 'phone', 'email', 'profession', 'service_type',
                 'project_name', 'budget', 'source', 'notes']


def _suggest_mapping(headers):
    """Guess a CRM field for each file header; '' means 'skip this column'."""
    mapping = {}
    for h in headers:
        key = str(h).strip().lower().replace(' ', '_').replace('-', '_')
        field = ''
        if any(k in key for k in ['phone', 'mobile', 'contact', 'cell', 'whatsapp']):
            field = 'phone'
        elif 'email' in key or 'mail' in key:
            field = 'email'
        elif any(k in key for k in ['profession', 'occupation', 'job']):
            field = 'profession'
        elif 'project' in key:
            field = 'project_name'
        elif any(k in key for k in ['service', 'type', 'plot', 'interest']):
            field = 'service_type'
        elif any(k in key for k in ['budget', 'price', 'amount']):
            field = 'budget'
        elif any(k in key for k in ['source', 'channel', 'campaign', 'origin']):
            field = 'source'
        elif any(k in key for k in ['note', 'comment', 'remark', 'desc']):
            field = 'notes'
        elif any(k in key for k in ['name', 'client', 'customer']):
            field = 'full_name'
        mapping[h] = field
    return mapping


def _parse_import_file(f):
    """Parse an uploaded .csv or .xlsx file -> (headers, rows as str dicts).

    Raises ValueError with a user-facing message on bad input.
    All cell values are stringified so rows are JSON-safe for raw_payload.
    """
    import csv as _csv
    import io as _io
    filename = (f.filename or '').lower()
    if filename.endswith('.xlsx'):
        try:
            import openpyxl
        except ImportError:
            raise ValueError("Excel support requires openpyxl (see requirements.txt)")
        try:
            wb = openpyxl.load_workbook(f, data_only=True, read_only=True)
        except Exception as e:
            raise ValueError(f"Could not read the Excel file: {e}")
        ws = wb.active
        rows_iter = ws.iter_rows(values_only=True)
        try:
            header_row = next(rows_iter)
        except StopIteration:
            raise ValueError("The Excel file is empty")
        headers = [str(h).strip() if h is not None else '' for h in header_row]
        rows = []
        for values in rows_iter:
            if all(v is None or str(v).strip() == '' for v in values):
                continue
            row = {}
            for h, v in zip(headers, values):
                if h:
                    # Numeric cells come back as floats — an integral float
                    # is really an int (phone numbers!): plain str() left a
                    # trailing '.0' on every phone in the file.
                    if v is None:
                        row[h] = ''
                    elif isinstance(v, float) and v.is_integer():
                        row[h] = str(int(v))
                    else:
                        row[h] = str(v).strip()
            rows.append(row)
        return headers, rows
    if filename.endswith('.csv'):
        import codecs as _codecs
        raw = f.read()
        # Facebook/Meta lead exports come in two shapes: plain UTF-8 CSV and
        # UTF-16 (BOM-marked, usually tab-separated). Sniff the BOM so both
        # decode correctly instead of producing garbage headers.
        if raw.startswith((_codecs.BOM_UTF16_LE, _codecs.BOM_UTF16_BE)):
            content = raw.decode('utf-16', errors='replace')
        else:
            content = raw.decode('utf-8-sig', errors='replace')
        # newline='' leaves \r / \n / \r\n handling to the csv parser, as
        # its docs require; the default StringIO newline translation made a
        # bare \r inside a line raise
        # "_csv.Error: new-line character seen in unquoted field" (live 500
        # on a Meta seminar-leads export, 2026-11-01). The delimiter is
        # sniffed because Meta/Excel exports may be tab- or
        # semicolon-separated, not just comma-separated.
        try:
            dialect = _csv.Sniffer().sniff(content[:8192], delimiters=',\t;|')
        except _csv.Error:
            dialect = _csv.excel
        # Long form answers must not trip the default 128 KB field limit.
        _csv.field_size_limit(10 * 1024 * 1024)
        reader = _csv.DictReader(_io.StringIO(content, newline=''), dialect=dialect)
        try:
            headers = [str(h).strip() for h in (reader.fieldnames or []) if h]
            rows = []
            for r in reader:
                row = {}
                for k, v in r.items():
                    if k is None:
                        continue
                    row[str(k).strip()] = '' if v is None else str(v).strip()
                if any(row.values()):
                    rows.append(row)
        except _csv.Error as e:
            raise ValueError(f"Could not parse the CSV file: {e}")
        return headers, rows
    raise ValueError("Unsupported file type. Upload a .csv or .xlsx file.")


def _apply_mapping(rows, mapping):
    """Rewrite raw rows to canonical CRM field keys per user mapping.

    Unmapped ('' / unknown) columns are skipped, as required.
    """
    if not isinstance(mapping, dict):
        return rows
    out = []
    for row in rows:
        mapped = {}
        for header, field in mapping.items():
            if field in IMPORT_FIELDS and header in row and row[header] != '':
                mapped[field] = row[header]
        out.append(mapped)
    return out


@leads_bp.route('/import/preview', methods=['POST'])
@jwt_required()
def preview_import():
    """Step 1 of mapped import: upload a file, get its headers, a suggested
    column mapping and the first 5 parsed rows. Writes nothing to the DB."""
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({"error": "No file selected"}), 400
    try:
        headers, rows = _parse_import_file(f)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    if not headers:
        return jsonify({"error": "No headers found in the file"}), 400
    return jsonify({
        "headers": headers,
        "suggested_mapping": _suggest_mapping(headers),
        "fields": IMPORT_FIELDS,
        "preview_rows": rows[:5],
        "total_rows": len(rows),
    }), 200


@leads_bp.route('/import', methods=['POST'])
@jwt_required()
def import_leads():
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    
    from app.utils.phone import normalize_phone
    from app.utils.security import sanitize_input
    from app.tasks import assign_lead_owner_auto
    import csv
    import io

    duplicate_action = (
        request.form.get('duplicate_strategy') or
        request.form.get('duplicate_action') or
        request.args.get('duplicate_action') or
        'merge'
    )
    default_assigned_to = request.form.get('assigned_to_id')
    default_owner_id = int(default_assigned_to) if default_assigned_to and default_assigned_to.isdigit() else None

    rows = []
    default_source = request.form.get('default_source') or 'Imported'

    # Check for file upload (.csv or .xlsx, via the shared parser)
    if 'file' in request.files:
        f = request.files['file']
        if not f.filename:
            return jsonify({"error": "No file selected"}), 400
        try:
            _headers, rows = _parse_import_file(f)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        # Manual column mapping (from /import/preview step): the frontend
        # sends mapping as a JSON string; unmapped columns are skipped.
        mapping_raw = request.form.get('mapping')
        if mapping_raw:
            try:
                import json as _json
                rows = _apply_mapping(rows, _json.loads(mapping_raw))
            except Exception:
                return jsonify({"error": "Invalid mapping JSON"}), 400
    elif request.is_json:
        data = request.json or {}
        rows = data.get('leads', [])
        if data.get('mapping'):
            rows = _apply_mapping(rows, data['mapping'])
        duplicate_action = data.get('duplicate_strategy', data.get('duplicate_action', duplicate_action))
        if data.get('assigned_to_id'):
            default_owner_id = int(data['assigned_to_id'])
        if data.get('default_source'):
            default_source = data['default_source']
    else:
        return jsonify({"error": "Please provide a CSV file or JSON body with leads"}), 400

    if not rows:
        return jsonify({"error": "No lead records found in the import payload"}), 400

    def get_val(row, *aliases):
        for a in aliases:
            for k in row.keys():
                if k.strip().lower() == a.lower():
                    v = row[k]
                    return str(v).strip() if v is not None else ""
        return ""

    # Name/phone/email are core profile fields (stored on the Contact and
    # rendered from there), so they are excluded from questionnaire_answers.
    # Profession/service_type/budget are likewise excluded under their raw
    # header names: they are already stored (and rendered) under the
    # canonical keys below, so a raw 'Profession' key would render the
    # same value twice in the profile. Every OTHER non-empty column in
    # the row is a form question the client expects to see in the lead
    # profile's "Custom Lead Form Answers" — the same convention the Meta
    # webhook path uses (app/tasks.py stores all non-core field_data into
    # questionnaire_answers).
    _CORE_IMPORT_KEYS = {
        a.strip().lower() for a in (
            'Full Name', 'Name', 'Customer Name', 'full_name',
            'Phone Number', 'Phone', 'Mobile', 'Contact Number',
            'phone', 'phone_raw', 'phone_number',
            'WhatsApp Number', 'WhatsApp', 'whatsapp_number',
            'Email', 'Email Address', 'email',
            'Profession', 'Occupation', 'Job', 'profession',
            'Job Title', 'job_title',
            'Service Type', 'Service', 'Property Type', 'service_type',
            'Budget Range', 'Budget', 'budget',
        )
    }

    def extra_answers(row):
        out = {}
        for k, v in row.items():
            if not isinstance(k, str):
                continue
            key = k.strip()
            if not key or key.lower() in _CORE_IMPORT_KEYS:
                continue
            val = str(v).strip() if v is not None else ""
            if val:
                out[key] = val
        return out

    def build_questionnaire_answers(row):
        qa = {"profession": profession, "service_type": service_type, "budget": budget_str}
        qa.update(extra_answers(row))
        return qa

    total = len(rows)
    imported = 0
    duplicates_merged = 0
    duplicates_skipped = 0
    errors = []

    terminal_stages = [
        'SOLD', 'CLOSED_LOST', 'INVALID', 'BOUGHT_ELSEWHERE', 'UNREACHABLE'
    ]

    for idx, row in enumerate(rows, 1):
        try:
            full_name = get_val(row, 'Full Name', 'Name', 'Customer Name', 'full_name')
            phone_raw = clean_phone_str(get_val(row, 'Phone Number', 'Phone', 'Mobile', 'Contact Number', 'phone', 'phone_raw', 'phone_number', 'WhatsApp Number', 'WhatsApp', 'whatsapp_number'))
            if phone_raw and phone_raw.lower().startswith('p:'):
                # Meta lead-export CSVs prefix phone values with 'p:'
                phone_raw = phone_raw[2:].strip()
            email = get_val(row, 'Email', 'Email Address', 'email')
            profession = get_val(row, 'Profession', 'Occupation', 'Job', 'profession', 'Job Title', 'job_title')
            service_type = get_val(row, 'Service Type', 'Service', 'Property Type', 'service_type')
            project_name = get_val(row, 'Project Name', 'Project', 'project', 'project_name')
            source = get_val(row, 'Source', 'Lead Source', 'source') or default_source
            notes = get_val(row, 'Notes', 'Remarks', 'Comment', 'notes')
            budget_str = get_val(row, 'Budget Range', 'Budget', 'budget')

            if not phone_raw and not full_name:
                continue

            if not full_name:
                full_name = "Valued Customer"

            phone_norm = normalize_phone(phone_raw) if phone_raw else None
            
            # Find duplicate contact
            existing_contact = None
            if phone_norm:
                existing_contact = Contact.query.filter_by(phone_normalized=phone_norm).first()
            if not existing_contact and phone_raw:
                existing_contact = Contact.query.filter_by(phone_raw=phone_raw).first()
            if not existing_contact and email:
                existing_contact = Contact.query.filter_by(email=email).first()

            if existing_contact:
                if duplicate_action == 'skip':
                    duplicates_skipped += 1
                    continue
                else:
                    # Auto-merge / update existing contact
                    if profession and not existing_contact.profession:
                        existing_contact.profession = profession
                    if service_type and not existing_contact.service_type:
                        existing_contact.service_type = service_type
                    if email and not existing_contact.email:
                        existing_contact.email = email
                    
                    # Check if there is an active opportunity
                    active_opp = Opportunity.query.filter_by(
                        contact_id=existing_contact.id,
                        is_deleted=False
                    ).filter(~Opportunity.pipeline_stage.in_(terminal_stages)).first()

                    if active_opp:
                        if service_type and not active_opp.service_type:
                            active_opp.service_type = service_type
                        if notes:
                            n = Note(
                                opportunity_id=active_opp.id,
                                contact_id=existing_contact.id,
                                created_by_id=user_id,
                                content=f"[Import Update] {notes}"
                            )
                            db.session.add(n)
                        duplicates_merged += 1
                        continue
                    else:
                        # Existing contact has no active open leads -> create a new Opportunity
                        inquiry = Inquiry(
                            contact_id=existing_contact.id,
                            utm_source=source,
                            project_interest=project_name,
                            raw_payload=row,
                            submitted_at=datetime.now(timezone.utc)
                        )
                        db.session.add(inquiry)
                        db.session.flush()

                        assigned_id = default_owner_id
                        if not assigned_id:
                            auto_owner = assign_lead_owner_auto(app=current_app)
                            assigned_id = auto_owner.id if auto_owner else user_id

                        new_opp = Opportunity(
                            contact_id=existing_contact.id,
                            inquiry_id=inquiry.id,
                            assigned_to_id=assigned_id,
                            assigned_date=datetime.now(timezone.utc) if assigned_id else None,
                            pipeline_stage=PipelineStage.NEW,
                            service_type=service_type,
                            questionnaire_answers=build_questionnaire_answers(row)
                        )
                        db.session.add(new_opp)
                        if notes:
                            db.session.flush()
                            n = Note(opportunity_id=new_opp.id, contact_id=existing_contact.id, created_by_id=user_id, content=notes)
                            db.session.add(n)
                        imported += 1
            else:
                # Brand new contact
                contact = Contact(
                    full_name=sanitize_input(full_name),
                    phone_raw=sanitize_input(phone_raw),
                    phone_normalized=phone_norm,
                    email=sanitize_input(email) if email else None,
                    profession=sanitize_input(profession) if profession else None,
                    service_type=sanitize_input(service_type) if service_type else None,
                    source=sanitize_input(source)
                )
                db.session.add(contact)
                db.session.flush()

                inquiry = Inquiry(
                    contact_id=contact.id,
                    utm_source=source,
                    project_interest=project_name,
                    raw_payload=row,
                    submitted_at=datetime.now(timezone.utc)
                )
                db.session.add(inquiry)
                db.session.flush()

                assigned_id = default_owner_id
                if not assigned_id:
                    auto_owner = assign_lead_owner_auto(app=current_app)
                    assigned_id = auto_owner.id if auto_owner else user_id

                opp = Opportunity(
                    contact_id=contact.id,
                    inquiry_id=inquiry.id,
                    assigned_to_id=assigned_id,
                    assigned_date=datetime.now(timezone.utc) if assigned_id else None,
                    pipeline_stage=PipelineStage.NEW,
                    service_type=service_type,
                    questionnaire_answers=build_questionnaire_answers(row)
                )
                db.session.add(opp)
                if notes:
                    db.session.flush()
                    n = Note(opportunity_id=opp.id, contact_id=contact.id, created_by_id=user_id, content=notes)
                    db.session.add(n)
                imported += 1

        except Exception as e:
            errors.append(f"Row {idx}: {str(e)}")

    db.session.commit()

    return jsonify({
        "status": "success",
        "total_rows": total,
        "total_processed": total,
        "imported": imported,
        "created_count": imported,
        "duplicates_merged": duplicates_merged,
        "merged_count": duplicates_merged,
        "duplicates_skipped": duplicates_skipped,
        "skipped_count": duplicates_skipped,
        # Aliases kept for the older import UI (previously served by the
        # removed duplicate handler): duplicates = matched existing contacts.
        "duplicates": duplicates_merged,
        "failed": len(errors),
        "message": f"Successfully imported {imported} lead(s) ({duplicates_merged} merged, {duplicates_skipped} skipped).",
        "errors": errors[:10]
    }), 200


# ---------------------------------------------------------------------------
# Duplicate Leads Cleanup & Auto-Merge API (Admin Only)
# ---------------------------------------------------------------------------

@leads_bp.route('/duplicate-count', methods=['GET'])
@jwt_required()
def get_duplicate_lead_count():
    claims = get_jwt()
    role = claims.get('role')
    if not is_admin(role):
        return jsonify({"error": "Admin access required"}), 403

    from app.utils.phone import extract_core_phone_digits
    from collections import defaultdict

    active_opps = Opportunity.query.filter(Opportunity.is_deleted == False).all()
    opps_by_contact = defaultdict(list)
    for opp in active_opps:
        opps_by_contact[opp.contact_id].append(opp)

    contacts = Contact.query.filter(Contact.is_deleted == False).all()
    contact_by_key = defaultdict(list)
    for c in contacts:
        core_digits = extract_core_phone_digits(c.phone_raw or c.phone_normalized)
        if core_digits and len(core_digits) >= 9:
            contact_by_key[f"phone:{core_digits}"].append(c)
        elif c.email:
            contact_by_key[f"email:{c.email.strip().lower()}"].append(c)

    duplicate_contact_groups = 0
    for key, c_list in contact_by_key.items():
        if len(c_list) > 1:
            duplicate_contact_groups += 1

    duplicate_leads_count = 0
    duplicate_groups_count = 0
    group_details = []

    visited_contacts = set()
    for key, c_list in contact_by_key.items():
        c_ids = [c.id for c in c_list]
        group_opps = [opp for c_id in c_ids for opp in opps_by_contact.get(c_id, [])]
        for c in c_list:
            visited_contacts.add(c.id)
        if len(group_opps) > 1:
            duplicate_groups_count += 1
            duplicate_leads_count += (len(group_opps) - 1)
            group_details.append({
                "group_key": key,
                "name": c_list[0].full_name,
                "phone": c_list[0].phone_raw,
                "total_leads": len(group_opps),
                "duplicate_count": len(group_opps) - 1
            })

    for c_id, opps in opps_by_contact.items():
        if c_id not in visited_contacts and len(opps) > 1:
            c = Contact.query.get(c_id)
            duplicate_groups_count += 1
            duplicate_leads_count += (len(opps) - 1)
            group_details.append({
                "group_key": f"contact:{c_id}",
                "name": c.full_name if c else "Unknown",
                "phone": c.phone_raw if c else None,
                "total_leads": len(opps),
                "duplicate_count": len(opps) - 1
            })

    return jsonify({
        "duplicate_groups": duplicate_groups_count,
        "duplicate_leads": duplicate_leads_count,
        "duplicate_contact_groups": duplicate_contact_groups,
        "details": group_details
    })


@leads_bp.route('/cleanup-duplicates', methods=['POST'])
@jwt_required()
def cleanup_duplicate_leads():
    claims = get_jwt()
    role = claims.get('role')
    user_id = int(get_jwt_identity())
    if not is_admin(role):
        return jsonify({"error": "Admin access required"}), 403

    from app.utils.phone import extract_core_phone_digits
    from collections import defaultdict

    merged_opps_count = 0
    merged_contacts_count = 0

    # Step 1: Consolidate duplicate Contacts sharing the same phone or email
    contacts = Contact.query.filter(Contact.is_deleted == False).order_by(Contact.id.asc()).all()
    contact_by_key = defaultdict(list)
    for c in contacts:
        core_digits = extract_core_phone_digits(c.phone_raw or c.phone_normalized)
        if core_digits and len(core_digits) >= 9:
            contact_by_key[f"phone:{core_digits}"].append(c)
        elif c.email:
            contact_by_key[f"email:{c.email.strip().lower()}"].append(c)

    for key, c_list in contact_by_key.items():
        if len(c_list) > 1:
            primary_contact = c_list[0]
            for secondary_contact in c_list[1:]:
                Opportunity.query.filter_by(contact_id=secondary_contact.id).update(
                    {"contact_id": primary_contact.id}, synchronize_session='fetch'
                )
                Inquiry.query.filter_by(contact_id=secondary_contact.id).update(
                    {"contact_id": primary_contact.id}, synchronize_session='fetch'
                )
                CallLog.query.filter_by(contact_id=secondary_contact.id).update(
                    {"contact_id": primary_contact.id}, synchronize_session='fetch'
                )
                Note.query.filter_by(contact_id=secondary_contact.id).update(
                    {"contact_id": primary_contact.id}, synchronize_session='fetch'
                )
                Appointment.query.filter_by(contact_id=secondary_contact.id).update(
                    {"contact_id": primary_contact.id}, synchronize_session='fetch'
                )
                Reservation.query.filter_by(contact_id=secondary_contact.id).update(
                    {"contact_id": primary_contact.id}, synchronize_session='fetch'
                )

                if not primary_contact.email and secondary_contact.email:
                    primary_contact.email = secondary_contact.email
                if not primary_contact.profession and secondary_contact.profession:
                    primary_contact.profession = secondary_contact.profession
                if not primary_contact.service_type and secondary_contact.service_type:
                    primary_contact.service_type = secondary_contact.service_type

                secondary_contact.is_deleted = True
                secondary_contact.deleted_at = datetime.now(timezone.utc)
                merged_contacts_count += 1

    db.session.flush()

    # Step 2: Merge duplicate Opportunities for every Contact
    all_opps = Opportunity.query.filter(Opportunity.is_deleted == False).order_by(Opportunity.created_at.asc()).all()
    opps_by_contact = defaultdict(list)
    for opp in all_opps:
        opps_by_contact[opp.contact_id].append(opp)

    for contact_id, opp_list in opps_by_contact.items():
        if len(opp_list) > 1:
            def opp_priority(o):
                stage_val = o.pipeline_stage.value if hasattr(o.pipeline_stage, 'value') else str(o.pipeline_stage)
                has_calls = CallLog.query.filter_by(opportunity_id=o.id).count()
                has_notes = Note.query.filter_by(opportunity_id=o.id).count()
                score = (has_calls * 5) + (has_notes * 3)
                if stage_val not in ['NEW']:
                    score += 20
                return score

            sorted_opps = sorted(opp_list, key=opp_priority, reverse=True)
            primary_opp = sorted_opps[0]
            duplicate_opps = sorted_opps[1:]

            contact_obj = Contact.query.get(contact_id)

            for dup_opp in duplicate_opps:
                CallLog.query.filter_by(opportunity_id=dup_opp.id).update(
                    {"opportunity_id": primary_opp.id}, synchronize_session='fetch'
                )
                Appointment.query.filter_by(opportunity_id=dup_opp.id).update(
                    {"opportunity_id": primary_opp.id}, synchronize_session='fetch'
                )
                Note.query.filter_by(opportunity_id=dup_opp.id).update(
                    {"opportunity_id": primary_opp.id}, synchronize_session='fetch'
                )
                Reservation.query.filter_by(opportunity_id=dup_opp.id).update(
                    {"opportunity_id": primary_opp.id}, synchronize_session='fetch'
                )

                if dup_opp.questionnaire_answers:
                    merged_qa = dict(primary_opp.questionnaire_answers or {})
                    merged_qa.update(dup_opp.questionnaire_answers)
                    primary_opp.questionnaire_answers = merged_qa

                if not primary_opp.project_id and dup_opp.project_id:
                    primary_opp.project_id = dup_opp.project_id

                stage_str = dup_opp.pipeline_stage.value if hasattr(dup_opp.pipeline_stage, 'value') else str(dup_opp.pipeline_stage)
                created_str = dup_opp.created_at.strftime('%Y-%m-%d %H:%M') if dup_opp.created_at else 'N/A'
                merge_note = Note(
                    opportunity_id=primary_opp.id,
                    contact_id=contact_id,
                    created_by_id=user_id,
                    content=f"📌 [Auto-Merge] Merged duplicate lead #{dup_opp.id} (Stage: {stage_str}, Created: {created_str}) into this primary lead."
                )
                db.session.add(merge_note)

                dup_opp.is_deleted = True
                dup_opp.deleted_at = datetime.now(timezone.utc)

                audit = AuditLog(
                    user_id=user_id,
                    table_name='opportunities',
                    record_id=dup_opp.id,
                    action='DELETE',
                    field_name='is_deleted',
                    old_value='False',
                    new_value=f"Auto-merged into primary lead #{primary_opp.id}"
                )
                db.session.add(audit)

                merged_opps_count += 1

    db.session.commit()

    return jsonify({
        "status": "success",
        "merged_opportunities": merged_opps_count,
        "merged_contacts": merged_contacts_count,
        "message": f"Successfully cleaned and merged {merged_opps_count} duplicate lead(s) into their primary leads!"
    }), 200


@leads_bp.route('/sample-csv', methods=['GET'])
def download_sample_csv():
    """Generates and serves a sample CSV template for importing leads."""
    import io
    import csv
    from flask import Response
    
    output = io.StringIO()
    writer = csv.writer(output)
    
    # Standard CSV Headers
    writer.writerow([
        'Full Name',
        'Phone Number',
        'Email Address',
        'Profession',
        'Lead Source',
        'Project or Service Type',
        'Budget (BDT)',
        'Notes'
    ])
    
    # Realistic Sample Rows
    writer.writerow([
        'Dr. Aminul Islam',
        '+8801711223344',
        'aminul.islam@example.com',
        'Doctor',
        'Facebook Ads',
        'Residential Plot 5 Katha',
        '8500000',
        'Interested in South-facing plot, wants visit next Friday'
    ])
    writer.writerow([
        'Farhana Sultana',
        '+8801819876543',
        'farhana.sultana@example.com',
        'Banker',
        'Website Form',
        'Commercial Plot',
        '12000000',
        'Prefers 3-year installment facility'
    ])
    writer.writerow([
        'Engr. Zahid Hasan',
        '+8801915678901',
        'zahid.hasan@example.com',
        'Civil Engineer',
        'Walk-in',
        'Duplex Plot 10 Katha',
        '18000000',
        'Urgent inquiry, cash buyer'
    ])
    
    response = Response(output.getvalue(), mimetype='text/csv')
    response.headers['Content-Disposition'] = 'attachment; filename=southeast_landmark_leads_sample.csv'
    return response
