"""HTTP schema application adapter used by the migration CLI."""
from __future__ import annotations
import hashlib, os, pathlib, re, ssl, urllib.error, urllib.request
from typing import Iterable
from .journal import EXIT_ERROR
DEFAULT_SCHEMA_DIR = pathlib.Path(__file__).parents[3] / "futureagi" / "tracer" / "services" / "trajectdb" / "schema"
def split_sql(text: str) -> list[str]:
    out=[]; buf=[]; quote=None; line=False; block=False; i=0
    while i<len(text):
        c=text[i]; n=text[i+1] if i+1<len(text) else ""
        if line:
            buf.append(c); line=c!="\n"; i+=1; continue
        if block:
            buf.append(c)
            if c=="*" and n=="/": buf.append(n); i+=2; block=False
            else: i+=1
            continue
        if quote:
            buf.append(c)
            if c==quote:
                if n==quote: buf.append(n); i+=2; continue
                quote=None
            i+=1; continue
        if c=="-" and n=="-": buf.extend((c,n)); i+=2; line=True; continue
        if c=="/" and n=="*": buf.extend((c,n)); i+=2; block=True; continue
        if c in "'\"`": quote=c; buf.append(c); i+=1; continue
        if c==";":
            sql="".join(buf).strip()
            if sql and re.sub(r"(?s)(?:--[^\n]*|/\*.*?\*/|\s)+", "", sql): out.append(sql)
            buf=[]
        else: buf.append(c)
        i+=1
    sql="".join(buf).strip()
    if sql and re.sub(r"(?s)(?:--[^\n]*|/\*.*?\*/|\s)+", "", sql): out.append(sql)
    return out
class TrajectDBHTTP:
    def __init__(self,url: str,api_key: str = "",timeout: float = 120,ca_cert: str | None = None):
        # The CA that signed the server's certificate, and then only that one.
        ca_cert=os.environ.get("TRAJECTDB_CA_CERT","") if ca_cert is None else ca_cert
        self._tls=ssl.create_default_context(cafile=ca_cert) if ca_cert else None
        self.url=url.rstrip("/")+"/"; self.api_key=api_key; self.timeout=timeout
    def execute(self,sql: str) -> str:
        headers={"Content-Type":"text/plain; charset=utf-8"}
        if self.api_key: headers.update({"Authorization":f"Bearer {self.api_key}","X-API-Key":self.api_key})
        req=urllib.request.Request(self.url,data=sql.encode(),headers=headers,method="POST")
        try:
            with urllib.request.urlopen(req,timeout=self.timeout,context=self._tls) as r: return r.read().decode("utf-8","replace")
        except urllib.error.HTTPError as exc: raise RuntimeError(f"TrajectDB HTTP {exc.code}: {exc.read().decode('utf-8','replace')[:500]}") from exc
        except urllib.error.URLError as exc: raise RuntimeError(f"TrajectDB unavailable at {self.url}: {exc}") from exc

def schema_files(directory: pathlib.Path = DEFAULT_SCHEMA_DIR) -> list[pathlib.Path]:
    files=sorted(directory.glob("[0-9][0-9][0-9]_*.sql"))
    if not files: raise FileNotFoundError(f"no numbered schema files under {directory}")
    return files

def apply_schema(client: TrajectDBHTTP, directory: pathlib.Path = DEFAULT_SCHEMA_DIR, *, dry_run: bool = True, selected: Iterable[str] | None = None) -> list[dict[str,object]]:
    files=[directory/name for name in selected] if selected else schema_files(directory); plan=[]
    for path in files:
        raw=path.read_bytes(); statements=split_sql(raw.decode()); plan.append({"file":path.name,"checksum":hashlib.sha256(raw).hexdigest(),"statements":len(statements)})
    if dry_run: return plan
    for path,item in zip(files,plan):
        for statement in split_sql(path.read_text()): client.execute(statement)
    return plan
