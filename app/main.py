"""拼布拆缝清单服务（FastAPI）。

启动：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
或 Docker Compose：
    docker compose up --build
然后打开 http://localhost:8000/docs 试算并登记实拆。
"""

from __future__ import annotations

import sqlite3
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.exceptions import RequestValidationError

from . import services
from .database import init_db, connect
from .schemas import ManifestCreate, CutCreate, PieceIn, SeamIn


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(
    title="拼布拆缝清单 API",
    summary="两个班合做拼布的撤展拆缝分法试算与实拆登记",
    version="1.0.0",
    lifespan=lifespan,
    description=(
        "录入最多 16 块等大布片、各班署名片与最少片数、每道缝的两端和长度；"
        "系统枚举全部二分，给出两班各自靠剩余缝线连片、待拆缝总长最短的分法；"
        "老师登记现场实拆（允许清单外的缝），下一份清单按剩下的缝重排；"
        "若已分不出合法两片，则返回实拆记录与返工提示。"
    ),
)


def get_db():
    conn = connect()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


@app.exception_handler(services.ApiError)
async def api_error_handler(_request: Request, exc: services.ApiError):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message})


@app.exception_handler(RequestValidationError)
async def validation_handler(_request: Request, exc: RequestValidationError):
    return JSONResponse(
        status_code=422,
        content={"detail": "输入校验失败", "errors": exc.errors()},
    )


@app.get("/api/health", tags=["系统"], summary="健康检查")
def health(db: sqlite3.Connection = Depends(get_db)):
    try:
        db.execute("SELECT 1").fetchone()
        db_ok = True
    except Exception:
        db_ok = False
    return {"status": "ok" if db_ok else "degraded", "database": db_ok}


@app.get("/", response_class=HTMLResponse, tags=["系统"], include_in_schema=False)
def index():
    return HTMLResponse(
        """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<title>拼布拆缝清单</title>
<style>body{font-family:system-ui,"PingFang SC","Microsoft YaHei",sans-serif;
max-width:760px;margin:48px auto;padding:0 20px;line-height:1.7;color:#222}
a{color:#1a5fb4} .card{border:1px solid #ddd;border-radius:12px;padding:20px 24px;margin:16px 0}
code{background:#f4f4f5;padding:2px 6px;border-radius:6px}</style></head>
<body><h1>🧵 拼布拆缝清单服务</h1>
<p>两个班合做的拼布撤展时，需要分成各自能带走的一整片。本服务给出<b>待拆缝总长最短</b>的分法，
并记录老师现场实拆、按剩余缝重排清单、在无法分两片时给出返工提示。</p>
<div class="card"><h2>开始使用</h2>
<ul>
<li><a href="/docs">/docs</a> — Swagger 交互文档（试算分法、登记实拆）</li>
<li><a href="/redoc">/redoc</a> — ReDoc 文档</li>
<li><a href="/api/health">/api/health</a> — 健康检查</li>
</ul>
<p>最快体验：在 <code>POST /api/demo/manifest</code> 点 <b>Try it out → Execute</b>，
会自动创建一份 8 块布片的演示清单并返回最优分法；随后用
<code>POST /api/manifests/{id}/cuts</code> 登记拆缝，再调用
<code>POST /api/manifests/{id}/plans</code> 重排。</p></div>
<p style="color:#888">FastAPI + SQLite · 最多 16 块布片 · 枚举 2^n 分法</p>
</body></html>"""
    )


# ---------------------------------------------------------------------------
# 清单
# ---------------------------------------------------------------------------

@app.post(
    "/api/manifests",
    response_model=None,
    status_code=201,
    tags=["拆缝清单"],
    summary="录入一份拆缝清单（布片、两个班的署名片与最少片数、所有缝线）",
)
def create_manifest(payload: ManifestCreate, db: sqlite3.Connection = Depends(get_db)):
    return services.create_manifest(db, payload)


@app.post(
    "/api/demo/manifest",
    response_model=None,
    status_code=201,
    tags=["拆缝清单"],
    summary="创建内置演示清单并立即试算（便于 /docs 一键体验）",
)
def create_demo(db: sqlite3.Connection = Depends(get_db)):
    return services.create_demo_manifest(db)


@app.get(
    "/api/manifests",
    tags=["拆缝清单"],
    summary="列出所有清单",
)
def list_manifests(db: sqlite3.Connection = Depends(get_db)):
    return {"items": services.list_manifests(db)}


@app.post(
    "/api/manifests/{manifest_id}/pieces",
    status_code=201,
    tags=["拆缝清单"],
    summary="向已有清单追加一块布片（最多 16 块）",
)
def add_piece(manifest_id: int, payload: PieceIn, db: sqlite3.Connection = Depends(get_db)):
    return services.add_piece(db, manifest_id, payload)


@app.post(
    "/api/manifests/{manifest_id}/seams",
    status_code=201,
    tags=["拆缝清单"],
    summary="向已有清单追加一道缝（连接两片、长度；编号可留空自动生成）",
)
def add_seam(manifest_id: int, payload: SeamIn, db: sqlite3.Connection = Depends(get_db)):
    return services.add_seam(db, manifest_id, payload)


@app.get(
    "/api/manifests/{manifest_id}",
    tags=["拆缝清单"],
    summary="查看清单全貌：布片/班级/缝线/实拆记录/最新试算",
)
def get_manifest(manifest_id: int, db: sqlite3.Connection = Depends(get_db)):
    return services.build_manifest_detail(db, manifest_id)


# ---------------------------------------------------------------------------
# 试算与版本
# ---------------------------------------------------------------------------

@app.post(
    "/api/manifests/{manifest_id}/plans",
    tags=["试算分法"],
    summary="按当前剩下的缝试算最优分法，生成新一版拆缝清单并保存",
)
def create_plan(manifest_id: int, db: sqlite3.Connection = Depends(get_db)):
    return services.solve_and_save(db, manifest_id)


@app.get(
    "/api/manifests/{manifest_id}/plans",
    tags=["试算分法"],
    summary="列出该清单的历次试算版本",
)
def list_plans(manifest_id: int, db: sqlite3.Connection = Depends(get_db)):
    return {"items": services.list_plans(db, manifest_id)}


@app.get(
    "/api/manifests/{manifest_id}/plans/latest",
    tags=["试算分法"],
    summary="查看最新一版试算结果",
)
def latest_plan(manifest_id: int, db: sqlite3.Connection = Depends(get_db)):
    return services.latest_plan(db, manifest_id)


@app.get(
    "/api/manifests/{manifest_id}/plans/{plan_id}",
    tags=["试算分法"],
    summary="查看指定历史试算版本",
)
def get_plan(manifest_id: int, plan_id: int, db: sqlite3.Connection = Depends(get_db)):
    return services.get_plan(db, manifest_id, plan_id)


# ---------------------------------------------------------------------------
# 实拆登记
# ---------------------------------------------------------------------------

@app.post(
    "/api/manifests/{manifest_id}/cuts",
    tags=["实拆记录"],
    summary="登记一道现场已拆的缝（可以是清单以外的任意已录入缝）",
)
def register_cut(
    manifest_id: int, payload: CutCreate, db: sqlite3.Connection = Depends(get_db)
):
    return services.register_cut(db, manifest_id, payload)


@app.delete(
    "/api/manifests/{manifest_id}/cuts/{seam_id}",
    tags=["实拆记录"],
    summary="撤销/更正一条实拆登记（该缝重新计入剩余缝线）",
)
def delete_cut(manifest_id: int, seam_id: int, db: sqlite3.Connection = Depends(get_db)):
    return services.delete_cut(db, manifest_id, seam_id)
