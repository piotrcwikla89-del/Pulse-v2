# PyInstaller: buduje PulsePlanista.exe (Windows, jeden plik, offline).
# Użycie: pyinstaller packaging/PulsePlanista.spec --noconfirm
import os

ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))

a = Analysis(
    [os.path.join(ROOT, "local_app.py")],
    pathex=[ROOT],
    binaries=[],
    datas=[
        (os.path.join(ROOT, "templates"), "templates"),
        (os.path.join(ROOT, "static"), "static"),
    ],
    hiddenimports=[
        "routers.planista",
        "services.planner.ingest",
        "services.planner.excel_import",
        "services.planner.plan_excel",
        "services.planner.thumbnails",
        "pdf_extractor_core.extraction.internal_colors",
        "uvicorn.logging",
        "uvicorn.loops.auto",
        "uvicorn.protocols.http.auto",
        "uvicorn.protocols.websockets.auto",
        "uvicorn.lifespan.on",
    ],
    hookspath=[],
    runtime_hooks=[],
    excludes=["psycopg2", "gunicorn", "watchdog", "cv2", "numpy", "pytesseract"],
    noarchive=False,
)
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="PulsePlanista",
    debug=False,
    strip=False,
    upx=True,
    console=True,  # konsola pokazuje adres i pozwala zatrzymać Ctrl+C
)
