"""内存版 Session，只实现 airlock 各模块用到的 SQL 形态，用于无 Postgres 环境的测试。

这不是通用 SQL 引擎：它按本仓库实际出现的语句模式匹配（INSERT/UPDATE/SELECT、
RETURNING、JOIN、相关子查询、FOR UPDATE、ON CONFLICT DO NOTHING），
保证领域规则（许可状态机、九成估计、留底/作废）可以端到端验证。
行同时保留裸列名与“别名.列名”两套键，方便 WHERE/ORDER BY/投影统一处理。
"""
import re
from datetime import datetime


class FakeDB:
    def __init__(self):
        self.tables = {
            "users": [],
            "feed_control": [],
            "audit_events": [],
            "air_circuits": [],
            "pressure_log": [],
            "flow_fits": [],
            "flow_forecast": [],
            "dispatches": [],
            "dispatched_hours": [],
            "valve_shutdowns": [],
            "recovery_retests": [],
            "reopen_permits": [],
            "valve_reopenings": [],
        }
        self.sequences = {"valve_shutdowns": 0, "recovery_retests": 0, "valve_reopenings": 0}

    # ---- Session 接口 ----
    def one(self, sql, params=()):
        rows = self._run(sql, params)
        return rows[0] if rows else None

    def all(self, sql, params=()):
        return self._run(sql, params)

    def execute(self, sql, params=()):
        return len(self._run(sql, params))

    # ------------------------------------------------------------------
    def _run(self, sql, params):
        text = " ".join(sql.split())
        if text.startswith("INSERT"):
            return self._insert(text, params)
        if text.startswith("UPDATE"):
            return self._update(text, params)
        if text.startswith("SELECT"):
            return self._select(text, params)
        raise AssertionError(f"未支持的 SQL: {text}")

    def _insert(self, text, params):
        head, values_part = re.split(r"VALUES\s*", text, maxsplit=1, flags=re.IGNORECASE)
        match = re.match(r"\s*INSERT INTO (\w+)\s*\(([^)]+)\)", head)
        assert match, text
        table, columns_text = match.groups()
        columns = [c.strip() for c in columns_text.split(",")]
        values_part = values_part.strip()
        # 平衡括号扫描，跳过 VALUES 列表内部（datetime 等自带括号）。
        depth = 0
        end = 0
        for index, char in enumerate(values_part):
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
                if depth == 0:
                    end = index
                    break
        tuple_text = values_part[1:end]
        rest = values_part[end + 1:]
        # 按顶层逗号切分取值槽位，只有 %s 槽位消耗入参，字面量直接取值。
        slots = _split_top_level(tuple_text)
        param_iter = iter(params)
        values = []
        for slot in slots:
            slot = slot.strip()
            if slot == "%s":
                values.append(next(param_iter))
            else:
                values.append(_literal(slot))
        conflict_match = re.search(r"ON CONFLICT \(([^)]+)\) DO NOTHING", rest)
        conflict = conflict_match.group(1) if conflict_match else None
        returning = "RETURNING" in rest
        row = {column: value for column, value in zip(columns, values)}
        if table in self.sequences:
            self.sequences[table] += 1
            row.setdefault("id", self.sequences[table])
        for stamp in ("recorded_at", "created_at"):
            if stamp in self._columns(table) and stamp not in row:
                row[stamp] = datetime(2026, 11, 25, 8, 0, 0)
        if conflict:
            conflict_cols = [c.strip() for c in conflict.split(",")]
            for existing in self.tables[table]:
                if all(existing.get(c) == row.get(c) for c in conflict_cols):
                    return []
        self.tables[table].append(row)
        return [dict(row)] if returning else [row]

    def _update(self, text, params):
        match = re.match(r"UPDATE (\w+) SET (.+?) WHERE (.+?)(?: FOR UPDATE)?$", text)
        assert match, text
        table, assignments, where_sql = match.groups()
        set_cols = [part.split("=")[0].strip() for part in assignments.split(",")]
        set_values = params[:len(set_cols)]
        where_params = params[len(set_cols):]
        changed = []
        for row in self.tables[table]:
            if _match_where(row, where_sql, where_params):
                for column, value in zip(set_cols, set_values):
                    row[column] = value
                changed.append(row)
        return changed

    def _select(self, text, params):
        if text.startswith("SELECT 1 AS hit"):
            table = re.search(r"FROM (\w+)", text).group(1)
            where = text.split("WHERE", 1)[1].replace(" LIMIT 1", "").replace(" FOR UPDATE", "")
            for row in self.tables[table]:
                if _match_where(row, where, params):
                    return [{"hit": 1}]
            return []
        if re.match(r"SELECT COUNT\(\*\) AS n FROM \w+$", text):
            table = text.split("FROM", 1)[1].strip()
            return [{"n": len(self.tables[table])}]
        return self._generic_select(text, params)

    def _generic_select(self, text, params):
        body = text.replace(" FOR UPDATE", "")
        limit = None
        if " LIMIT 1" in body:
            limit = 1
            body = body.replace(" LIMIT 1", "")
        # 顶层 FROM：若有子查询（括号），取最后一个右括号之后的 FROM；否则取唯一 FROM。
        if ")" in body:
            scope = body[body.rfind(")") + 1:]
            tail = scope.split(" FROM ", 1)[1]
        else:
            tail = body.split(" FROM ", 1)[1]
        from_match = re.match(
            r"(\w+)(?: (\w+))?(?: (LEFT )?JOIN (\w+) (\w+) ON (.+?))?"
            r"(?: WHERE | ORDER BY | GROUP BY |$)",
            tail,
        )
        assert from_match, body
        table, alias, left_kw, join_table, join_alias, join_on = from_match.groups()
        alias = alias or table
        left_join = left_kw is not None
        if join_on:
            join_on = join_on.split(" WHERE ")[0]
        rows = []
        for base in self.tables[table]:
            composed = _qualify(base, alias)
            if not join_table:
                rows.append({**composed, **_plain(composed, alias)})
                continue
            partners = [
                item for item in self.tables[join_table]
                if _join_matches(composed, _qualify(item, join_alias), join_on)
            ]
            if partners:
                for item in partners:
                    rows.append(_merge_rows(composed, _qualify(item, join_alias), alias, join_alias))
            elif left_join:
                rows.append({**composed, **_plain(composed, alias)})
        rows = [self._attach_subqueries(row, body) for row in rows]
        if " WHERE " in body:
            where_sql = body.split(" WHERE ", 1)[1].split(" ORDER BY")[0].split(" GROUP BY")[0]
            rows = [row for row in rows if _match_where(row, where_sql, params)]
        if " ORDER BY" in body:
            rows = _order_rows(rows, body.split(" ORDER BY", 1)[1])
        if "SELECT *" not in body:
            rows = [_project(row, _strip_subqueries(body)) for row in rows]
        return rows[:limit] if limit else rows

    def _attach_subqueries(self, row, body):
        result = dict(row)
        pattern = re.compile(
            r"\(SELECT (COUNT\(\*\)|MIN\(\w+\.\w+\)) FROM (\w+) (\w+) "
            r"WHERE .+?\) AS (\w+)"
        )
        for match in pattern.finditer(body):
            aggregate, sub_table, sub_alias, label = match.groups()
            # 从整段匹配文本里取 WHERE ... 与右括号之间的条件，避开 COUNT(*) 自带括号。
            clause_text = match.group(0)
            sub_where = clause_text.split(" WHERE ", 1)[1].rsplit(")", 1)[0]
            min_col = aggregate[4:-1].split(".", 1)[1] if aggregate.startswith("MIN(") else None
            candidates = [
                item for item in self.tables[sub_table]
                if _subquery_match(row, item, sub_alias, sub_where)
            ]
            if aggregate.startswith("COUNT"):
                result[label] = len(candidates)
            else:
                result[label] = min((item[min_col] for item in candidates), default=None)
        return result

    def _columns(self, table):
        rows = self.tables[table]
        return set(rows[0].keys()) if rows else set()


def _split_top_level(text):
    parts, depth, current = [], 0, []
    for char in text:
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
        if char == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(char)
    if current:
        parts.append("".join(current))
    return parts


def _literal(slot):
    slot = slot.strip()
    if slot.startswith("'") and slot.endswith("'"):
        return slot[1:-1]
    if slot.isdigit():
        return int(slot)
    if slot.upper() in ("TRUE", "FALSE"):
        return slot.upper() == "TRUE"
    if slot.upper() == "NULL":
        return None
    return slot


def _qualify(row, alias):
    # 只产出“别名.列名”键；裸列名由合并阶段按主表优先保留，避免同名列互相覆盖。
    return {f"{alias}.{key}": value for key, value in row.items()}


def _merge_rows(left, right, left_alias, right_alias):
    merged = dict(left)
    merged.update(right)
    # 裸列名：主表列优先，附加右表中不重名的列。
    for key, value in _plain(right, right_alias).items():
        if key not in _plain(left, left_alias):
            merged[key] = value
    for key, value in _plain(left, left_alias).items():
        merged.setdefault(key, value)
    return merged


def _plain(qualified, alias):
    prefix = alias + "."
    return {key[len(prefix):]: value for key, value in qualified.items() if key.startswith(prefix)}


def _join_matches(composed, candidate, join_on):
    for clause in join_on.split(" AND "):
        left, right = [part.strip() for part in clause.split("=")]
        left_value = composed.get(left, candidate.get(left))
        right_value = candidate.get(right, composed.get(right))
        if left_value != right_value:
            return False
    return True


def _match_where(row, where_sql, params):
    clauses = [clause.strip() for clause in re.split(r"\s+AND\s+", where_sql)]
    params = list(params)
    for clause in clauses:
        if "%" in clause:
            column, raw_op = [part.strip() for part in clause.split(None, 1)]
            op = raw_op.replace("%s", "").strip() or "="
            if not params:
                return False
            expected = params.pop(0)
            if op == "=" and row.get(column) != expected:
                return False
        elif " IS NOT NULL" in clause:
            if row.get(clause.replace(" IS NOT NULL", "").strip()) is None:
                return False
        elif " IS NULL" in clause:
            if row.get(clause.replace(" IS NULL", "").strip()) is not None:
                return False
        else:
            # 裸列真值条件（如 AND passed）；含操作符的其它条件不在本仓库出现。
            if any(mark in clause for mark in ("=", "<", ">", " IS ")):
                continue
            column = clause.split(".", 1)[1] if "." in clause else clause
            if not row.get(column):
                return False
    return True


def _subquery_match(outer, candidate, alias, where_sql):
    for clause in re.split(r"\s+AND\s+", where_sql):
        clause = clause.strip()
        if "=" in clause:
            left, right = [part.strip() for part in clause.split("=", 1)]
            if left.startswith(alias + "."):
                left_value = candidate.get(left.split(".", 1)[1])
            else:
                left_value = outer.get(left)
            if right.startswith(alias + "."):
                right_value = candidate.get(right.split(".", 1)[1])
            else:
                right_value = outer.get(right)
            if left_value != right_value:
                return False
        else:
            # 裸列条件（如 AND r.passed）：要求该列为真值。
            column = clause.split(".", 1)[1] if clause.startswith(alias + ".") else clause
            if not candidate.get(column):
                return False
    return True


def _order_rows(rows, order_sql):
    ordered = list(rows)
    for key in reversed([part.strip() for part in order_sql.split(",")]):
        descending = key.endswith("DESC")
        column = key.replace("DESC", "").replace("ASC", "").strip()

        def value(row, column=column):
            if column in row:
                return row[column]
            # 限定名（如 s.stopped_at）或裸名回退到任意同后缀键。
            suffix = "." + column
            for key_name, cell in row.items():
                if key_name == column or key_name.endswith(suffix):
                    return cell
            return None

        ordered.sort(key=lambda row: (value(row) is None, value(row)), reverse=descending)
    return ordered


def _strip_subqueries(body):
    """投影前把相关子查询替换为其别名，避免逗号切分破坏列清单。"""
    pattern = re.compile(
        r"\(SELECT (?:COUNT\(\*\)|MIN\(\w+\.\w+\)) FROM \w+ \w+ WHERE .*?\) AS (\w+)"
    )
    return pattern.sub(lambda match: match.group(1), body)


def _project(row, body):
    select_part = body.split(" FROM ", 1)[0].replace("SELECT", "").strip()
    projected = {}
    for item in [part.strip() for part in select_part.split(",")]:
        if re.fullmatch(r"\w+\.\*", item):
            prefix = item[:-1]  # 去掉 "*"，保留 "r."
            for key, value in row.items():
                if key.startswith(prefix) and key.count(".") == 1:
                    projected[key.split(".", 1)[1]] = value
        elif " AS " in item:
            source, label = [part.strip() for part in item.split(" AS ")]
            projected[label] = row.get(source)
        elif "." in item:
            projected[item.split(".", 1)[1]] = row.get(item)
        else:
            projected[item] = row.get(item)
    return projected
