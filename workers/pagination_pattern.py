"""Utilities for detecting URL pagination patterns and generating page URLs."""
from __future__ import annotations

from urllib.parse import urlparse, parse_qs, urlencode, urlunparse


def analyze_pagination_urls(urls: list[str]) -> dict | None:
    """
    Detect pagination pattern from a list of URLs navigated in order.

    Examples:
      ['/c', '/c?offset=24', '/c?offset=48'] →
        {type:'query_param', param:'offset', step:24, start:0, page1_has_param:False}
      ['?page=1', '?page=2', '?page=3'] →
        {type:'query_param', param:'page', step:1, start:1, page1_has_param:True}
    """
    if not urls:
        return None

    # Deduplicate while preserving order
    seen: set[str] = set()
    unique: list[str] = []
    for u in urls:
        if u not in seen:
            seen.add(u)
            unique.append(u)

    if len(unique) < 2:
        return None

    parsed = [urlparse(u) for u in unique]
    all_qs = [parse_qs(p.query, keep_blank_values=True) for p in parsed]

    # ── Strategy 1: param present in ALL URLs, changes monotonically ──────────
    all_keys: set[str] = set()
    for qs in all_qs:
        all_keys.update(qs.keys())

    for param in sorted(all_keys):  # sorted for determinism
        indexed_vals: list[tuple[int, int]] = []
        ok = True
        for idx, qs in enumerate(all_qs):
            if param not in qs:
                ok = False
                break
            try:
                indexed_vals.append((idx, int(qs[param][0])))
            except (ValueError, IndexError):
                ok = False
                break
        if not ok or len(indexed_vals) < 2:
            continue
        nums = [v for _, v in indexed_vals]
        diffs = [nums[i + 1] - nums[i] for i in range(len(nums) - 1)]
        if len(set(diffs)) == 1 and diffs[0] > 0:
            step = diffs[0]
            raw_start = nums[0]

            # Normalize start: back-extrapolate to the canonical first-page value.
            # For step=1 (page params): page numbering always starts at 1.
            # For step>1 (offset params): canonical first offset is start % step (usually 0).
            if step == 1 and raw_start > 1:
                start = 1
            elif step > 1 and raw_start >= step:
                start = raw_start % step
            else:
                start = raw_start

            first_qs = {k: v for k, v in all_qs[0].items() if k != param}
            base_query = urlencode(first_qs, doseq=True)
            base_url = urlunparse(parsed[0]._replace(query=base_query))
            return {
                "type": "query_param",
                "param": param,
                "step": step,
                "start": start,
                "page1_has_param": True,
                "base_url": base_url,
            }

    # ── Strategy 2: page 1 has NO params, pages 2+ have a numeric param ───────
    if not all_qs[0] and len(all_qs) >= 2:
        subseq = all_qs[1:]
        common = set(subseq[0].keys())
        for qs in subseq[1:]:
            common &= set(qs.keys())
        for param in sorted(common):
            try:
                nums = [int(qs[param][0]) for qs in subseq]
            except (ValueError, IndexError):
                continue
            if len(nums) == 1:
                # Only one data point (page 2): assume increment equals that value.
                step = nums[0]
            else:
                diffs = [nums[i + 1] - nums[i] for i in range(len(nums) - 1)]
                if len(set(diffs)) != 1 or diffs[0] <= 0:
                    continue
                step = diffs[0]

            # Infer canonical start so generation matches observed page-2 value.
            # Example: base, ?page=2, ?page=3  => step=1, nums[0]=2, start=1
            # and generation becomes: base, ?page=2, ?page=3...
            # Example offset: base, ?offset=24, ?offset=48 => start=0
            start = nums[0] - step

            base_url = urlunparse(parsed[0]._replace(query=""))
            return {
                "type": "query_param",
                "param": param,
                "step": step,
                "start": start,
                "page1_has_param": False,
                "base_url": base_url,
            }

    # ── Strategy 3: page number in path (e.g. /categoria/2/, /categoria/page-2/) ──
    if len(parsed) >= 2 and all(p.query == parsed[0].query for p in parsed):
        # Only process if they share the same query params
        import re
        paths = [p.path.strip('/') for p in parsed]
        parts_list = [path.split('/') for path in paths]
        
        if len(parts_list) >= 2:
            base_parts = parts_list[0]
            is_path_pagination = True
            
            # Identify if it's appending (/cat/ -> /cat/2/) or replacing (/cat/1/ -> /cat/2/)
            appended = len(parts_list[1]) > len(base_parts)
            
            def extract_trailing_number(s: str) -> tuple[str, int] | None:
                """Returns (prefix, number) if string ends with digits, else None."""
                m = re.search(r'^(\D*)(\d+)$', s)
                if m:
                    return m.group(1), int(m.group(2))
                return None
                
            prefix = ""
            base_num = None
            
            for idx, parts in enumerate(parts_list[1:], start=1):
                if appended:
                    if len(parts) != len(base_parts) + 1:
                        is_path_pagination = False
                        break
                    res = extract_trailing_number(parts[-1])
                    if not res:
                        is_path_pagination = False
                        break
                    curr_prefix, num = res
                    if idx == 1:
                        prefix = curr_prefix
                    elif curr_prefix != prefix:
                        is_path_pagination = False
                        break
                        
                    # Standard is page 2 is /2/, page 3 is /3/
                    if num != (idx + 1):
                        is_path_pagination = False
                        break
                else:
                    if len(parts) != len(base_parts):
                        is_path_pagination = False
                        break
                        
                    res_base = extract_trailing_number(base_parts[-1])
                    res_curr = extract_trailing_number(parts[-1])
                    
                    if not res_base or not res_curr:
                        is_path_pagination = False
                        break
                        
                    base_prefix, num_base_val = res_base
                    curr_prefix, num_curr_val = res_curr
                    
                    if base_prefix != curr_prefix:
                        is_path_pagination = False
                        break
                        
                    prefix = base_prefix
                    if base_num is None:
                        base_num = num_base_val
                        
                    # If page 1 is /cat/1/ then page 2 is /cat/2/ => diff is idx
                    if num_curr_val - base_num != idx:
                        is_path_pagination = False
                        break
                        
            if is_path_pagination:
                has_trailing = parsed[0].path.endswith('/')
                base_path = "/" + "/".join(base_parts)
                if has_trailing and not base_path.endswith('/'):
                    base_path += "/"
                    
                return {
                    "type": "path_segment",
                    "appended": appended,
                    "step": 1,
                    "start": 2 if appended else base_num,
                    "prefix": prefix,
                    "page1_has_param": not appended,
                    "base_url": urlunparse(parsed[0]._replace(path=base_path))
                }

    return None


def generate_category_page_urls(
    category_url: str, pattern: dict, max_pages: int = 200
) -> list[str]:
    """
    Apply a pagination pattern to a specific category URL, generating all page URLs.

    The category_url is the raw seed URL — the pagination param is stripped and
    re-applied according to the pattern, so the same pattern works for any
    category on the same site.
    """
    if not pattern:
        return []
        
    p_type = pattern.get("type")
    
    if p_type == "path_segment":
        urls: list[str] = []
        parsed = urlparse(category_url)
        path = parsed.path
        has_trailing_slash = path.endswith('/')
        path_clean = path.rstrip('/')
        
        appended = pattern.get("appended", True)
        start_val = pattern.get("start", 1)
        prefix = pattern.get("prefix", "")
        
        # If it's not appended (e.g. /cat/1/), the base url already has the page number, we must strip it
        if not appended:
            parts = path_clean.split('/')
            if parts:
                path_clean = '/'.join(parts[:-1])
                
        base_url = urlunparse(parsed._replace(path=path_clean + ('/' if has_trailing_slash else '')))
        
        for i in range(max_pages):
            if i == 0 and appended:
                urls.append(base_url)
            else:
                page_num = start_val + i if not appended else (2 + i - 1)
                new_path = path_clean + f"/{prefix}{page_num}" + ('/' if has_trailing_slash else '')
                urls.append(urlunparse(parsed._replace(path=new_path)))
        return urls

    if p_type != "query_param":
        return []

    param: str = pattern["param"]
    step: int = pattern["step"]
    start: int = pattern.get("start", 0)
    page1_has_param: bool = pattern.get("page1_has_param", False)

    # Strip the pagination param from the seed URL to get a clean base
    parsed = urlparse(category_url)
    qs = parse_qs(parsed.query, keep_blank_values=True)
    base_qs = {k: v for k, v in qs.items() if k != param}
    base_query = urlencode(base_qs, doseq=True)
    base_url = urlunparse(parsed._replace(query=base_query))

    urls: list[str] = []
    for i in range(max_pages):
        if i == 0 and not page1_has_param:
            urls.append(base_url)
        else:
            value = start + i * step
            sep = "&" if "?" in base_url else "?"
            urls.append(f"{base_url}{sep}{param}={value}")

    return urls


def describe_pattern(pattern: dict) -> str:
    """Short human-readable summary of the pattern (for UI labels)."""
    if not pattern:
        return "Sin patrón"
    if pattern.get("type") == "query_param":
        p1 = "(sin parámetro)" if not pattern.get("page1_has_param") else f"?{pattern['param']}={pattern['start']}"
        return (
            f"param='{pattern['param']}' incremento={pattern['step']} pág1={p1}"
        )
    if pattern.get("type") == "path_segment":
        return f"ruta='/N/' appended={pattern.get('appended')}"
    return str(pattern)


def explain_pattern(pattern: dict) -> str:
    """Full human-readable explanation with URL examples."""
    if not pattern:
        return "No se pudo detectar patrón."

    if pattern.get("type") == "path_segment":
        appended = pattern.get("appended", True)
        base = pattern.get("base_url", "https://ejemplo.com/categoria/")
        if not base.endswith('/'):
            base += '/'

        examples = []
        for i in range(3):
            if i == 0 and appended:
                examples.append(f"Pág 1 → {base}")
            else:
                page_num = i + (1 if appended else pattern.get("start", 1))
                examples.append(f"Pág {i+1} → {base}{page_num}/")

        return (
            f"✓ Se ha detectado paginación basada en la RUTA (Path segment).\n"
            f"El número de página se añade al final de la URL.\n\n"
            f"URLs generadas (ejemplo):\n" + "\n".join(examples)
        )

    if pattern.get("type") != "query_param":
        return "No se pudo detectar patrón."

    param = pattern["param"]
    step = pattern["step"]
    page1_has_param = pattern.get("page1_has_param", False)
    start = pattern.get("start", 0)
    base = pattern.get("base_url", "https://ejemplo.com/categoria")

    # Build example URLs
    examples = []
    for i in range(3):
        if i == 0 and not page1_has_param:
            examples.append(f"Pág 1 → {base}")
        else:
            val = start + i * step
            sep = "&" if "?" in base else "?"
            examples.append(f"Pág {i+1} → {base}{sep}{param}={val}")

    lines = [
        f"✓ Patrón detectado: parámetro URL '{param}', incremento {step}",
        f"   Página 1: {'sin parámetro (URL base)' if not page1_has_param else f'?{param}={start}'}",
        f"   Ejemplo de generación:",
    ]
    for ex in examples:
        lines.append(f"     {ex}")
    lines.append(f"   → Se generarán automáticamente todas las páginas hasta encontrar la última.")
    return "\n".join(lines)
