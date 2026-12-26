import zipfile,io
from fastapi.testclient import TestClient
from app.main import app
def test_docx_valid():
    c=TestClient(app)
    r=c.post("/api/document/docx",json={"title":"Resume","text":"SUMMARY\nNurse with experience.\n\nEXPERIENCE\nStaff Nurse"})
    assert r.status_code==200 and "wordprocessingml" in r.headers["content-type"]
    z=zipfile.ZipFile(io.BytesIO(r.content))
    assert "word/document.xml" in z.namelist()
    assert b"Staff Nurse" in z.read("word/document.xml")
def test_office_all():
    c=TestClient(app); body={"title":"Report","text":"Title line\nItem  42\n\nSecond slide\n- point"}
    for ext in ("xlsx","pptx"):
        r=c.post(f"/api/document/{ext}",json=body); assert r.status_code==200
        z=zipfile.ZipFile(io.BytesIO(r.content)); assert "[Content_Types].xml" in z.namelist()
    r=c.post("/api/document/pdf",json=body); assert r.status_code==200 and r.content.startswith(b"%PDF")
