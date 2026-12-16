#!/usr/bin/env python3
"""مزامنة منتجات سلة → جدول ks_products (جهاز الخدمة الذاتية).

الاستخدام:
  python3 -I salla_sync.py --db DB_FILE --out OUT_DIR SALLA_PAGE_FILE [SALLA_PAGE_FILE ...]

- SALLA_PAGE_FILE: نتيجة products_list (بدون format) محفوظة في ملف — يقبل غلاف أداة MCP أو JSON خام.
- DB_FILE: نتيجة SQL محفوظة لـ json_agg من ks_products (انظر SYNC.md).
- يطلع ملفات SQL مرقمة في OUT_DIR (كل ملف أقل من ~200KB) + summary.json.

قواعد ثابتة:
- ما يلمس ks_settings (أسعار الصيانة) ولا أي جدول ثاني.
- price_lock = true → ما يغيّر السعر.
- الباركود والماركة ما تنكتب إلا إذا كانت فاضية.
- ما يغيّر الظهور/الإخفاء (active) أبداً — المخفي في سلة يظل ظاهر بالكشك لو له كمية (يُباع بالفرع).
  المنتجات اللي انحذفت من سلة تنذكر في التقرير بس.
- لو عدد المنتجات المسحوبة أقل من total في سلة → يوقف بدون أي تعديل.
"""
import json, sys, os, re, argparse

QX = 99  # كمية "غير محدودة"
CH = int(os.environ.get("SYNC_CHUNK", "9000"))  # حجم كل ملف SQL (حروف)


def load_json_blob(path):
    t = open(path, encoding="utf-8").read()
    try:
        j = json.loads(t)
        if isinstance(j, dict) and "result" in j and isinstance(j["result"], str):
            t = j["result"]
        else:
            return j
    except Exception:
        pass
    # غلاف: ابحث عن أول { أو [ صالح
    for opener, closer in (("{\"status\"", "}"), ("[{", "]"), ("{", "}")):
        a = t.find(opener)
        b = t.rfind(closer)
        while a != -1 and b > a:
            try:
                return json.loads(t[a:b + 1])
            except Exception:
                b = t.rfind(closer, a, b)
    raise SystemExit(f"ما قدرت أقرأ JSON من {path}")


def amt(x):
    if isinstance(x, dict):
        x = x.get("amount")
    try:
        return round(float(x), 2)
    except Exception:
        return None


def map_product(p):
    unl = bool(p.get("unlimited_quantity"))
    qty = QX if unl else int(p.get("quantity") or 0)
    price = amt(p.get("price")) or 0
    reg = amt(p.get("regular_price"))
    old = reg if (reg and reg > price + 0.009) else None
    imgs = [im.get("url") for im in (p.get("images") or []) if im.get("url")]
    main = p.get("main_image") or p.get("thumbnail") or (imgs[0] if imgs else None)
    colors = None
    opts = [o for o in (p.get("options") or []) if (o.get("purpose") in (None, "variants")) and o.get("values")]
    skus = [s for s in (p.get("skus") or []) if s.get("status", "active") == "active"]
    if opts and skus:
        vid = {}
        o_out = []
        for k, o in enumerate(opts):
            vals = []
            for v in o["values"]:
                vid[v["id"]] = (k, v.get("name"))
                d = {"n": v.get("name")}
                if v.get("image_url"):
                    d["img"] = v["image_url"]
                vals.append(d)
            o_out.append({"n": o.get("name") or "الخيار", "v": vals})
        s_out = []
        for s in skus:
            sel = [None] * len(opts)
            for rv in s.get("related_option_values") or []:
                if rv in vid:
                    k, n = vid[rv]
                    sel[k] = n
            if any(x is None for x in sel):
                continue
            q = QX if s.get("unlimited_quantity") else int(s.get("stock_quantity") or 0)
            b = (s.get("barcode") or s.get("sku") or s.get("gtin") or "").strip()
            row = {"v": sel, "q": q}
            if b:
                row["b"] = b
            s_out.append(row)
        if s_out:
            colors = {"o": o_out, "s": s_out}
    bc = (p.get("sku") or p.get("barcode") or p.get("gtin") or "").strip() or None
    brand = (p.get("brand") or {}).get("name") if isinstance(p.get("brand"), dict) else None
    cats = [c.get("id") for c in (p.get("categories") or []) if isinstance(c, dict)]
    return {
        "salla_id": str(p["id"]), "name": (p.get("name") or "").strip(), "price": price, "old_price": old,
        "qty": qty, "image_url": main, "images": imgs or None, "colors": colors,
        "salla_status": p.get("status"), "active": p.get("status") != "hidden",
        "barcode": bc, "brand": brand, "cats": cats,
    }


def ikey(u):
    """نفس الصورة بمقاسات مختلفة لها نفس الذيل في سلة."""
    if not u:
        return None
    b = u.rsplit("/", 1)[-1]
    return b.rsplit("-", 1)[-1].rsplit(".", 1)[0]


def num(x):
    try:
        return round(float(x), 2)
    except Exception:
        return None


def norm_json(x):
    return json.dumps(x, ensure_ascii=False, sort_keys=True) if x is not None else None


def sq(s):
    return s.replace("'", "''")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("pages", nargs="+")
    a = ap.parse_args()

    # سلة
    S = {}
    total = None
    for f in a.pages:
        j = load_json_blob(f)
        data = j.get("data") if isinstance(j, dict) else j
        if isinstance(j, dict):
            pg = j.get("pagination") or {}
            if pg.get("total") is not None:
                total = int(pg["total"])
        for p in data or []:
            S[str(p["id"])] = p
    if total is not None and len(S) < total:
        raise SystemExit(f"⛔ سحبت {len(S)} منتج بس من أصل {total} في سلة — وقفت بدون تعديل. اسحب كل الصفحات.")
    if len(S) < 300:
        raise SystemExit(f"⛔ عدد منتجات سلة قليل بشكل غريب ({len(S)}) — وقفت بدون تعديل.")

    # قاعدة الكشك
    D = load_json_blob(a.db)
    if isinstance(D, list) and D and isinstance(D[0], dict) and len(D[0]) == 1:
        D = list(D[0].values())[0]
    byS = {str(r["salla_id"]): r for r in D if r.get("salla_id")}
    ids = {r["id"] for r in D}

    upd, ins, deact = [], [], []
    for sid, p in S.items():
        m = map_product(p)
        r = byS.get(sid)
        if not r:
            continue
        ch = {}
        if m["name"] and m["name"] != (r.get("name") or ""):
            ch["name"] = m["name"]
        if not r.get("price_lock"):
            if num(r.get("price")) != m["price"]:
                ch["price"] = m["price"]
            if num(r.get("old_price")) != m["old_price"]:
                ch["old_price"] = m["old_price"]
        if int(r.get("qty") or 0) != m["qty"]:
            ch["qty"] = m["qty"]
        if m["image_url"] and ikey(m["image_url"]) != ikey(r.get("image_url")) and ikey(r.get("image_url")) not in [ikey(u) for u in (m["images"] or [])]:
            # نغيّر الصورة الرئيسية بس لو صورة الكشك انشالت من سلة
            ch["image_url"] = m["image_url"]
        if m["images"] and [ikey(u) for u in m["images"]] != [ikey(u) for u in (r.get("images") or [])]:
            ch["images"] = m["images"]
        if norm_json(m["colors"]) != norm_json(r.get("colors")):
            # لا تمسح ألوان مكتوبة يدوي لمنتج ما عنده خيارات في سلة إلا لو كانت من سلة (فيها b أو q)
            if m["colors"] is not None or (isinstance(r.get("colors"), dict) and r["colors"].get("s")):
                ch["colors"] = m["colors"]
        if m["salla_status"] != r.get("salla_status"):
            ch["salla_status"] = m["salla_status"]
        if not r.get("barcode") and m["barcode"]:
            ch["barcode"] = m["barcode"]
        if not r.get("brand") and m["brand"]:
            ch["brand"] = m["brand"]
        if ch:
            ch["id"] = r["id"]
            upd.append(ch)

    # منتجات انحذفت من سلة
    for sid, r in byS.items():
        if sid not in S and r.get("active"):
            deact.append({"id": r["id"], "name": r.get("name")})

    # منتجات جديدة في سلة (معروضة للبيع ولها صورة) — التصنيف بالتصويت من منتجات نفس تصنيف سلة
    votes = {}
    for sid, r in byS.items():
        if sid in S and r.get("category"):
            for c in map_product(S[sid])["cats"]:
                votes.setdefault(c, {}).setdefault(r["category"], 0)
                votes[c][r["category"]] += 1
    skipped = []
    for sid, p in S.items():
        if sid in byS:
            continue
        m = map_product(p)
        if m["salla_status"] != "sale" or not m["image_url"]:
            continue
        tally = {}
        for c in m["cats"]:
            for k, v in (votes.get(c) or {}).items():
                tally[k] = tally.get(k, 0) + v
        if not tally:
            skipped.append({"salla_id": sid, "name": m["name"], "why": "ما عرفت القسم"})
            continue
        cat = max(tally.items(), key=lambda kv: kv[1])[0]
        nid = "S" + sid
        if nid in ids:
            continue
        ins.append({"id": nid, "salla_id": sid, "name": m["name"], "category": cat, "brand": m["brand"],
                    "price": m["price"], "old_price": m["old_price"], "qty": m["qty"], "image_url": m["image_url"],
                    "images": m["images"], "colors": m["colors"], "barcode": m["barcode"],
                    "salla_status": m["salla_status"], "active": True, "source": "salla"})

    os.makedirs(a.out, exist_ok=True)
    for f in os.listdir(a.out):
        if f.endswith(".sql"):
            os.remove(os.path.join(a.out, f))
    files = []

    def flush(kind, rows):
        if not rows:
            return
        chunk, size = [], 0
        for r in rows + [None]:
            js = json.dumps(r, ensure_ascii=False) if r else ""
            if r is None or size + len(js) > CH:
                if chunk:
                    payload = sq(json.dumps(chunk, ensure_ascii=False))
                    if kind == "upd":
                        sql = f"select ks_salla_apply('{payload}'::jsonb) as updated;"
                    else:
                        sql = (
                            "insert into ks_products(id,salla_id,name,category,brand,price,old_price,qty,image_url,images,colors,barcode,salla_status,active,source) "
                            "select d->>'id',d->>'salla_id',d->>'name',d->>'category',d->>'brand',(d->>'price')::numeric,(d->>'old_price')::numeric,(d->>'qty')::int,"
                            "d->>'image_url',d->'images',nullif(d->'colors','null'::jsonb),d->>'barcode',d->>'salla_status',true,'salla' "
                            f"from jsonb_array_elements('{payload}'::jsonb) d on conflict (id) do nothing returning id;"
                        )
                    fn = os.path.join(a.out, f"{len(files):02d}_{kind}.sql")
                    open(fn, "w", encoding="utf-8").write(sql)
                    files.append(fn)
                chunk, size = [], 0
            if r is not None:
                chunk.append(r)
                size += len(js)

    flush("upd", upd)
    flush("ins", ins)
    fields = {}
    for u in upd:
        for k in u:
            if k != "id":
                fields[k] = fields.get(k, 0) + 1
    summary = {"salla_products": len(S), "kiosk_linked": len(byS), "updated_rows": len(upd), "changed_fields": fields,
               "inserted": [{"name": i["name"], "category": i["category"]} for i in ins],
               "missing_in_salla_still_active": deact, "skipped_new": skipped, "sql_files": files}
    json.dump(summary, open(os.path.join(a.out, "summary.json"), "w"), ensure_ascii=False, indent=1)
    print(json.dumps({k: v for k, v in summary.items() if k != "sql_files"}, ensure_ascii=False)[:4000])
    print("SQL files:", *files, sep="\n")


if __name__ == "__main__":
    main()
