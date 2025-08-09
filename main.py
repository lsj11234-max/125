# -*- coding: utf-8 -*-
"""
행정사 사무소 안내 챗봇 – Kakao i OpenBuilder Skill 서버 (FastAPI)
Final – Apps Script(Web App) 연동 + 토큰 주입 + 시그니처 유연검증
- 상담/기타 접수 → GAS /exec 으로 JSON POST → 스프레드시트 적재
- 서비스 상세 열람 로그도 전송
- /admin/crm_status 로 최근 전송 결과 확인

필수 환경변수
- SERVICE_NAME=도움 행정사사무소
- CRM_WEBHOOK_URL=https://script.google.com/macros/s/xxxxxxxx/exec
- CRM_WEBHOOK_TOKEN=GAS_SECRET_TOKEN과_동일값
선택
- WEBHOOK_SECRET=임의문자열(없으면 검증 생략)
"""

import os
import re
import json
import hmac
import base64
import hashlib
import urllib.request
from urllib.error import URLError, HTTPError
from typing import Any, Dict, List, Optional, Tuple
from datetime import datetime, timedelta, timezone

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import JSONResponse

# -------------------- 설정 --------------------
SERVICE_NAME       = os.getenv("SERVICE_NAME", "행정사 사무소")
CRM_WEBHOOK_URL    = os.getenv("CRM_WEBHOOK_URL", "")
CRM_WEBHOOK_TOKEN  = os.getenv("CRM_WEBHOOK_TOKEN", "")
WEBHOOK_SECRET     = os.getenv("WEBHOOK_SECRET")
KST = timezone(timedelta(hours=9))

app = FastAPI(title=f"{SERVICE_NAME} Kakao Skill Server")

# -------------------- 메모리 --------------------
sessions: Dict[str, Dict[str, Any]] = {}
submissions: List[Dict[str, Any]] = []
service_views: List[Dict[str, Any]] = []
_last_crm: Dict[str, Any] = {"ok": False, "status": None, "body": None, "time": None, "error": None}

def _now() -> str:
    return (datetime.now(KST)).strftime("%Y-%m-%d %H:%M:%S")

# -------------------- Kakao 응답 유틸 --------------------
def q(label: str, message_text: Optional[str] = None):
    return {"label": label, "action": "message", "messageText": message_text or label}

def simple_text(text: str):
    return {"simpleText": {"text": text}}

def basic_card(title: str, desc: str, buttons: Optional[List[Dict[str, Any]]] = None):
    card = {"basicCard": {"title": title[:50] if title else "", "description": desc[:1000] if desc else ""}}
    if buttons:
        card["basicCard"]["buttons"] = buttons
    return card

def basic_carousel(items: List[Tuple[str, str]]):
    # items: [(title, description)]
    cards = []
    for title, desc in items:
        cards.append({
            "title": title[:50],
            "description": desc[:1000],
            "buttons": [{"label": "자세히 보기", "action": "message", "messageText": title}]
        })
    return {"carousel": {"type": "basicCard", "items": cards}}

def make_response(outputs: List[Dict[str, Any]], quick_replies: Optional[List[Dict[str, Any]]] = None):
    return {"version": "2.0", "template": {"outputs": outputs, "quickReplies": quick_replies or []}}

def chunk(lst, n):
    for i in range(0, len(lst), n):
        yield lst[i:i+n]

# -------------------- 서비스 카탈로그 --------------------
POPULAR = ["출입국·비자", "일반음식점 영업신고", "행정심판/이의신청/진정", "내용증명·사실확인서", "정보공개청구"]

SERVICE_CATALOG: Dict[str, Dict[str, Any]] = {
    "출입국·비자": {
        "desc": "체류연장, 자격변경, 초청장, 사증발급인정서 등 출입국 민원의 절차·서류 안내.",
        "examples": ["E-7 체류기간 연장", "F-2/F-5 자격변경", "C-3 초청장/사증발급인정서", "외국인등록, 체류지 변경"],
        "need": ["여권/ARC 사본", "재직·소득 증빙", "주소지 증빙", "초청/고용 관련 서류"],
        "process": ["사안 파악 → 필요서류 체크", "온라인/방문 접수", "추가보완 대응", "허가 결과 수령"],
        "notes": ["체류기한 만료 전 최소 2~4주 여유 권장", "자격별 심사 포인트 상이"],
        "timing": "보통 2~6주", "fee": "대행비 별도, 관납료 자격별 상이",
    },
    "일반음식점 영업신고": {
        "desc": "시설기준 점검·위생교육 확인·기초서류 사전정리 및 현장 보완 포인트 안내.",
        "examples": ["시설기준 체크리스트", "위생교육 이수 경로", "간판·배수·환기 보완"],
        "need": ["신분증", "임대차계약서/소유증빙", "건축물대장", "구청·소방 확인서류(필요시)"],
        "process": ["시설기준 확인", "위생교육 이수", "서류 준비", "관할 구청 신고", "현장 확인(필요시)"],
        "notes": ["시설기준 미달 시 보완 필요", "민원 대비"],
        "timing": "1~2주", "fee": "수수료 소액 + 대행비 별도",
    },
    "행정심판/이의신청/진정": {
        "desc": "처분취소·무효확인, 이의신청, 진정 등 전략 설계 및 입증 구조화.",
        "examples": ["학교폭력 불복", "영업정지·과태료 이의", "부작위 위법확인"],
        "need": ["처분서/통지서", "사실관계 타임라인", "증빙(사진/영상/녹취/공문)", "관련 법령·내부지침"],
        "process": ["기한 확인", "쟁점·입증계획", "서면 작성", "증거정리/보완", "제출·모니터링"],
        "notes": ["제소기간 엄수", "증거의 신뢰성 중요"],
        "timing": "1~3개월", "fee": "인지/송달료 소액, 대행·작성비 별도",
    },
    "내용증명·사실확인서": {
        "desc": "분쟁 예방/대응을 위한 통지 문서 및 사실구조화 지원.",
        "examples": ["채권·임대차 통지", "하자보수 요청", "사실확인서·진술서"],
        "need": ["인적사항", "사실관계 타임라인", "증빙(계약·송금·대화기록)", "요청사항 요지"],
        "process": ["사실정리", "리스크 점검", "문안 작성", "발송·도달 확인", "후속조치"],
        "notes": ["허위 기재 금지", "도달·수신증빙 확보"],
        "timing": "당일~3일", "fee": "우체국 접수비 + 작성비",
    },
    "정보공개청구": {
        "desc": "공개청구/이의신청 구조, 범위 설계, 비공개사유 대응 포인트.",
        "examples": ["감사결과/처분서", "용역계약·입찰자료", "회의록·결재문서"],
        "need": ["목적·활용계획", "소관기관 특정", "기간·키워드", "비공개 예상사유 검토"],
        "process": ["대상 특정", "청구서 작성·제출", "보완·제3자 통지", "부분공개/비공개 시 이의신청"],
        "notes": ["개인정보·영업비밀 비공개 범위 유의"],
        "timing": "10일 내(연장 가능)", "fee": "열람·사본 비용 가능, 작성·대행비 별도",
    },
    "법인/사업자": {"desc": "법인설립·정관·등기 이후 인허가 연계 안내"},
    "공장설립/개발행위": {"desc": "입지검토, 인허가 협의, 개발행위·공장등록"},
    "건설업/폐기물/에너지": {"desc": "면허·변경·양도양수, 폐기물처리업, 태양광 인허가"},
    "운전면허/벌점": {"desc": "행정처분 이의, 교육·특례 검토"},
    "학교폭력": {"desc": "분쟁조정·행정심판·서면 대응 구조화"},
    "외국인등록/체류": {"desc": "외국인등록, 체류지 변경, 가족초청"},
    "민원/진정": {"desc": "공사소음, 환경, 도로·안전 민원 서면 구성"},
}
ALL_SERVICE_NAMES = list(SERVICE_CATALOG.keys())

# -------------------- GAS(Webhook) 전송 --------------------
def post_crm(payload: Dict[str, Any]):
    """Apps Script Web App(/exec)으로 JSON POST. token 자동 주입."""
    global _last_crm
    _last_crm = {"ok": False, "status": None, "body": None, "time": _now(), "error": None}

    if not CRM_WEBHOOK_URL:
        _last_crm["error"] = "CRM_WEBHOOK_URL not set"
        return

    try:
        body = dict(payload)
        if CRM_WEBHOOK_TOKEN:
            body["token"] = CRM_WEBHOOK_TOKEN

        data = json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            CRM_WEBHOOK_URL,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=8) as r:
            _last_crm["status"] = r.status
            _last_crm["body"] = r.read().decode("utf-8", "ignore")
            _last_crm["ok"] = (200 <= r.status < 300)
    except (HTTPError, URLError) as e:
        _last_crm["error"] = str(e)
    except Exception as e:
        _last_crm["error"] = f"unexpected: {e}"

# -------------------- 세션/인삿말 --------------------
def ensure_session(user_key: str) -> Dict[str, Any]:
    if user_key not in sessions:
        sessions[user_key] = {"greeted": False, "stage": None, "contact": {}}
    return sessions[user_key]

def greeting_text() -> str:
    return (
        f"안녕하세요, {SERVICE_NAME}입니다.\n"
        "필요한 업무를 고르면 절차·서류·다음 행동을 안내합니다.\n\n"
        "• 인기 업무\n• 전체 업무\n• 연락 남기기(정형)\n• 기타 업무 남기기(자유)"
    )

# -------------------- 헬스 --------------------
@app.get("/")
async def root():
    return {"ok": True, "service": SERVICE_NAME, "time": _now(), "crm_webhook": bool(CRM_WEBHOOK_URL)}

@app.get("/health")
async def health():
    return {"status": "UP", "crm_webhook": bool(CRM_WEBHOOK_URL)}

# -------------------- 카카오 Webhook 서명(유연) --------------------
def verify_kakao_signature(req: Request, raw_body: bytes):
    if not WEBHOOK_SECRET:
        return
    signature = (req.headers.get("X-Request-Signature")
                 or req.headers.get("X-Request-Signature-V2")
                 or req.headers.get("Kakao-Signature"))
    if not signature:
        return
    mac = hmac.new(WEBHOOK_SECRET.encode("utf-8"), raw_body, hashlib.sha256)
    expected_b64 = base64.b64encode(mac.digest()).decode("utf-8")
    expected_hex = mac.hexdigest()
    sig = signature.strip().strip('"').strip("'")
    if not (hmac.compare_digest(sig, expected_b64) or hmac.compare_digest(sig, expected_hex)):
        raise HTTPException(status_code=401, detail="Invalid signature")

# -------------------- 접수 플로우 --------------------
MAIN_QUICK = [q("인기 업무"), q("전체 업무"), q("연락 남기기"), q("기타 업무 남기기"), q("도움말")]
PHONE_RE = re.compile(r"[0-9+][0-9\- ]{7,}")

def reset_flow(state: Dict[str, Any]):
    state["stage"] = None
    state["contact"] = {}

def start_contact_flow():
    return [simple_text("연락 남기기 절차를 시작합니다.\n이름을 입력해 주세요.")]

def handle_contact_stage(user_key: str, utter: str):
    s = ensure_session(user_key); c = s["contact"]

    if s["stage"] == "contact:name":
        c["name"] = utter.strip(); s["stage"] = "contact:phone"
        return [simple_text("연락처(전화번호)를 입력해 주세요.")], False

    if s["stage"] == "contact:phone":
        c["phone"] = " ".join(PHONE_RE.findall(utter)) or utter.strip()
        s["stage"] = "contact:category"
        return [
            simple_text("어떤 업무인지 선택하거나 입력해 주세요."),
            basic_carousel([(n, SERVICE_CATALOG[n]["desc"]) for n in POPULAR])
        ], False

    if s["stage"] == "contact:category":
        c["category"] = utter.strip(); s["stage"] = "contact:details"
        return [simple_text("간단한 내용(사실관계·희망사항)을 적어 주세요.")], False

    if s["stage"] == "contact:details":
        c["details"] = utter.strip()
        row = {"type":"contact","ts":_now(),"user_key":user_key,**c}
        submissions.append(row)
        post_crm({"kind":"submission", **row})
        reset_flow(s)
        return [simple_text("접수 완료. 확인 후 연락드리겠습니다.")], True

    s["stage"] = "contact:name"; s["contact"] = {}
    return start_contact_flow(), False

def start_misc_flow():
    return [simple_text("기타 업무 접수를 시작합니다.\n이름을 입력해 주세요.")]

def handle_misc_stage(user_key: str, utter: str):
    s = ensure_session(user_key); m = s["contact"]

    if s["stage"] == "misc:name":
        m["name"] = utter.strip(); s["stage"] = "misc:phone"
        return [simple_text("연락처(전화번호)를 입력해 주세요. 없으면 '건너뛰기'라고 적어주세요.")], False

    if s["stage"] == "misc:phone":
        m["phone"] = "" if utter.strip() == "건너뛰기" else (" ".join(PHONE_RE.findall(utter)) or utter.strip())
        s["stage"] = "misc:details"
        return [simple_text("자유롭게 내용을 적어 주세요.")], False

    if s["stage"] == "misc:details":
        m["details"] = utter.strip()
        row = {"type":"misc","ts":_now(),"user_key":user_key,
               "name":m.get("name",""),"phone":m.get("phone",""),
               "category":"기타","details":m.get("details","")}
        submissions.append(row)
        post_crm({"kind":"submission", **row})
        reset_flow(s)
        return [simple_text("기타 업무 접수 완료. 확인 후 연락드리겠습니다.")], True

    s["stage"] = "misc:name"; s["contact"] = {}
    return start_misc_flow(), False

# -------------------- 상세 안내 + 열람 로그 --------------------
def render_service_detail(name: str, user_key: Optional[str] = None) -> List[Dict[str, Any]]:
    view = {"ts": _now(), "user_key": user_key or "unknown", "service": name}
    service_views.append(view)
    post_crm({"kind":"service_view", **view})

    svc = SERVICE_CATALOG[name]
    outputs: List[Dict[str, Any]] = []

    body = svc.get("desc", "")
    ex = svc.get("examples")
    if ex: body += "\n\n[예시]\n- " + "\n- ".join(ex)
    outputs.append(basic_card(name, body, [
        {"label":"연락 남기기","action":"message","messageText":"연락 남기기"},
        {"label":"이걸로 진행","action":"message","messageText":f"[업무선택]{name}"}
    ]))
    if svc.get("need"):    outputs.append(simple_text("[필요서류]\n- " + "\n- ".join(svc["need"])))
    if svc.get("process"): outputs.append(simple_text("[절차]\n- " + "\n- ".join(svc["process"])))
    if svc.get("notes"):   outputs.append(simple_text("[주의사항]\n- " + "\n- ".join(svc["notes"])))
    t, f = svc.get("timing"), svc.get("fee")
    if t or f:
        lines=[]; 
        if t: lines.append(f"소요기간: {t}")
        if f: lines.append(f"비용/수수료: {f}")
        outputs.append(simple_text("[기간·비용]\n" + "\n".join(lines)))
    outputs.append(simple_text("필요하시면 '연락 남기기' 또는 '기타 업무 남기기'로 남겨 주세요."))
    return outputs

# -------------------- 인텐트 라우팅 --------------------
def handle_intent(user_key: str, utter: str) -> Dict[str, Any]:
    u = (utter or "").strip()
    s = ensure_session(user_key)

    if s["stage"]:
        if s["stage"].startswith("contact:"):
            outs,_ = handle_contact_stage(user_key,u); return make_response(outs,[q("취소"),*MAIN_QUICK])
        if s["stage"].startswith("misc:"):
            outs,_ = handle_misc_stage(user_key,u); return make_response(outs,[q("취소"),*MAIN_QUICK])

    if u.startswith("[업무선택]"):
        chosen = u.replace("[업무선택]","",1).strip()
        s["stage"]="contact:name"; s["contact"]={"category":chosen}
        return make_response(start_contact_flow(),[q("취소"),*MAIN_QUICK])

    if u in ("시작","메뉴","처음","홈"):
        return make_response([simple_text("원하시는 항목을 선택해 주세요.")], MAIN_QUICK)

    if u in ("도움말","help","사용법"):
        return make_response([simple_text(
            "• '인기/전체'에서 항목 탭 → 상세\n"
            "• '이걸로 진행' 누르면 접수 시작(이름부터)\n"
            "• '연락 남기기' 정형, '기타 업무 남기기' 자유 접수")], MAIN_QUICK)

    if u in ("연락 남기기","상담 연결","상담 신청"):
        s["stage"]="contact:name"; s["contact"]={}
        return make_response(start_contact_flow(),[q("취소"),*MAIN_QUICK])

    if u in ("기타 업무 남기기","기타업무 남기기","기타업무","기타"):
        s["stage"]="misc:name"; s["contact"]={}
        return make_response(start_misc_flow(),[q("취소"),*MAIN_QUICK])

    if u in ("취소","그만"):
        s["stage"]=None; s["contact"]={}
        return make_response([simple_text("진행을 취소했습니다.")], MAIN_QUICK)

    if u in ("인기 업무","인기"):
        items=[(n,SERVICE_CATALOG[n]["desc"]) for n in POPULAR]
        outs=[basic_carousel(items), simple_text("궁금한 항목을 탭하면 상세 안내로 이동합니다.")]
        return make_response(outs, MAIN_QUICK)

    if u in ("전체 업무","전체","목록"):
        outs=[simple_text("전체 업무 목록입니다. 원하는 항목을 탭하세요.")]
        for grp in chunk(ALL_SERVICE_NAMES,10):
            outs.append(basic_carousel([(n,SERVICE_CATALOG[n].get("desc","")) for n in grp]))
        return make_response(outs, MAIN_QUICK)

    if u in SERVICE_CATALOG:
        return make_response(render_service_detail(u, user_key=user_key),
                             [q("연락 남기기"), q("기타 업무 남기기"), *MAIN_QUICK])

    # 키워드 힌트
    if any(k in u for k in ["비자","체류","출입국","외국인"]):   return handle_intent(user_key,"출입국·비자")
    if any(k in u for k in ["음식","보건소","영업신고"]):         return handle_intent(user_key,"일반음식점 영업신고")
    if any(k in u for k in ["심판","이의","진정","불복"]):       return handle_intent(user_key,"행정심판/이의신청/진정")
    if any(k in u for k in ["내용증명","사실확인","진술"]):       return handle_intent(user_key,"내용증명·사실확인서")
    if any(k in u for k in ["정보공개","청구","비공개"]):         return handle_intent(user_key,"정보공개청구")

    return make_response([simple_text("표준 분류로 찾지 못했습니다.\n'연락 남기기' 또는 '기타 업무 남기기'로 남겨 주세요.")],
                         [q("연락 남기기"), q("기타 업무 남기기"), *MAIN_QUICK])

# -------------------- 인입 라우트 --------------------
@app.post("/message")
async def kakao_message(req: Request):
    try:
        raw = await req.body()
        verify_kakao_signature(req, raw)
        data = json.loads(raw.decode("utf-8"))

        user_key = data.get("userRequest", {}).get("user", {}).get("id") or \
                   data.get("userRequest", {}).get("user", {}).get("properties", {}).get("botUserKey") or \
                   "anonymous"
        utter = (data.get("userRequest", {}).get("utterance") or "").strip()

        s = ensure_session(user_key)
        outs: List[Dict[str, Any]] = []
        if not s.get("greeted"):
            outs.append(simple_text(greeting_text()))
            s["greeted"] = True

        intent = handle_intent(user_key, utter if utter else "메뉴")
        combined = outs + intent["template"]["outputs"]
        quick = intent["template"].get("quickReplies", MAIN_QUICK)
        return JSONResponse({"version":"2.0","template":{"outputs":combined,"quickReplies":quick}})
    except HTTPException as he:
        return JSONResponse({"error": he.detail}, status_code=he.status_code)
    except Exception as e:
        return JSONResponse(make_response([simple_text(f"오류가 발생했습니다: {e}")], MAIN_QUICK))

# -------------------- 관리자 --------------------
@app.get("/admin/submissions")
async def admin_submissions():
    return {"count": len(submissions), "items": submissions[-500:]}

@app.get("/admin/service_views")
async def admin_service_views():
    return {"count": len(service_views), "items": service_views[-1000:]}

@app.get("/admin/crm_status")
async def admin_crm_status():
    return _last_crm
