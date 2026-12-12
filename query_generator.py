import os
import traceback
import re
import json
from dotenv import load_dotenv
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from impact_analyzer import analyze_query_impact
from ollama_service import OllamaService
from query_history import save_history, timer
from database import get_database_dialect, get_engine, get_schema, refresh_schema_cache, set_active_database, validate_database_name
from schema_analyzer import find_schema_matches, get_query_entities, schema_as_prompt_text
from sql_explainer import explain_sql_query
from sql_validator import get_operation, get_optimization_suggestions, validate_sql_query

load_dotenv()

AI_PROVIDER = os.getenv("AI_PROVIDER", "local")
MAX_RESULT_ROWS = int(os.getenv("MAX_RESULT_ROWS", "100"))
QUERY_TIMEOUT = int(os.getenv("QUERY_TIMEOUT", "30"))
OLLAMA_SERVICE = OllamaService()
SQL_REQUEST_WORDS = {
    "all", "and", "any", "average", "by", "count", "delete", "display", "each",
    "find", "for", "from", "get", "greater", "group", "having", "insert",
    "less", "like", "limit", "list", "max", "min", "more", "order", "records",
    "remove", "rows", "select", "show", "sort", "sum", "table", "tables",
    "than", "the", "their", "to", "top", "total", "update", "where", "whose",
    "with",
}


def check_ollama_health():
    """Verify Ollama or Groq is reachable and configured."""
    return OLLAMA_SERVICE.health()


def clean_sql_output(response_text):
    """removes markdown formatting and extra whitespace from the SQL query"""
    clean_query = response_text.strip()
    clean_query = re.sub(r"^\s*```(?:sql)?\s*", "", clean_query, flags=re.IGNORECASE)
    clean_query = re.sub(r"\s*```\s*$", "", clean_query)
    sql_match = re.search(
        r"\b(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE|SHOW|DESCRIBE|DESC|EXPLAIN)\b.*?;",
        clean_query,
        re.DOTALL | re.IGNORECASE,
    )

    sql_query = sql_match.group(0) if sql_match else clean_query.strip()
    if re.match(r"^\s*(SELECT|INSERT|UPDATE|DELETE|CREATE|ALTER|DROP|TRUNCATE|SHOW|DESCRIBE|DESC|EXPLAIN)\b", sql_query, flags=re.IGNORECASE) and not sql_query.rstrip().endswith(";"):
        sql_query = sql_query.rstrip() + ";"
    return sql_query


def detect_request_intent(nl_query):
    """Detect broad operation and query concepts from natural language."""
    text_lower = nl_query.lower()
    operation_patterns = [
        ("DELETE", r"\b(delete|remove)\b"),
        ("DROP", r"\b(drop|remove table|delete table)\b"),
        ("TRUNCATE", r"\b(truncate|empty table)\b"),
        ("ALTER", r"\b(alter|add column|drop column|modify column|rename column)\b"),
        ("CREATE", r"\b(create table|create index|make table|new table)\b"),
        ("UPDATE", r"\b(update|change|modify|set|increase|decrease)\b"),
        ("INSERT", r"\b(insert|add|create|new record)\b"),
        ("SELECT", r"\b(show|list|get|find|display|count|average|sum|min|max|top|highest|lowest)\b"),
    ]
    operation = next(
        (name for name, pattern in operation_patterns if re.search(pattern, text_lower)),
        "SELECT",
    )
    concept_patterns = {
        "filter": r"\b(where|whose|with|having|older than|greater than|less than|equal|between|after|before)\b",
        "sort": r"\b(order|sort|highest|lowest|top|latest|oldest)\b",
        "group": r"\b(group by|per|each|by category|by department|by status)\b",
        "aggregate": r"\b(count|average|avg|sum|total|min|max|minimum|maximum)\b",
        "join": r"\b(join|with their|along with|related|for each)\b",
        "limit": r"\b(top|first|last|limit)\b",
        "date_filtering": r"\b(date|day|month|year|today|yesterday|after|before|between)\b",
        "comparison": r"\b(greater than|less than|more than|under|over|equal|at least|at most)\b",
        "calculation": r"\b(calculate|percentage|ratio|difference|increase|decrease)\b",
    }
    concepts = [
        concept for concept, pattern in concept_patterns.items()
        if re.search(pattern, text_lower)
    ]
    return {"operation": operation, "concepts": concepts}


def schema_supports_request(nl_query, database: str | None = None):
    """Return a clear unsupported message when the schema lacks required concepts."""
    text_lower = nl_query.lower()
    schema = get_schema(database)
    all_columns = [
        column["column_name"].lower()
        for columns in schema.values()
        for column in columns
    ]
    all_tables = [table.lower() for table in schema]
    intent = detect_request_intent(nl_query)
    if intent["operation"] in {"CREATE", "ALTER", "DROP", "TRUNCATE"}:
        return {"ok": True}

    age_requested = re.search(r"\b(age|aged|older than|younger than)\b", text_lower)
    has_age_attribute = any(
        re.search(r"(^|_)(age|dob|birth|birthdate|date_of_birth|birth_date)($|_)", column)
        or column in {"dateofbirth", "birthdate"}
        for column in all_columns
    )
    if age_requested and not has_age_attribute:
        return {
            "ok": False,
            "error": "The current database schema does not contain an age or date-of-birth attribute, so this request cannot be answered reliably using the available data.",
        }

    matches = find_schema_matches(nl_query, database)
    operation_is_global = re.search(r"\b(all|records|rows|tables|database|schema)\b", text_lower)
    aggregate_is_global = re.search(r"\b(count|total|how many)\b", text_lower)
    if not matches["tables"] and not matches["columns"] and not operation_is_global and not aggregate_is_global:
        return {
            "ok": False,
            "error": "I could not find tables or columns relevant to your request. Please try a more specific question.",
        }

    missing_table_words = [
        word for word in re.findall(r"\b[A-Za-z][A-Za-z0-9_]*\b", text_lower)
        if word.endswith("s") and word not in all_tables and word not in SQL_REQUEST_WORDS
    ]
    if missing_table_words and not matches["tables"] and not matches["columns"]:
        return {
            "ok": False,
            "error": f"The current database schema does not contain a matching table or column for: {', '.join(sorted(set(missing_table_words)))}.",
        }

    return {"ok": True}


def generate_sql_query(nl_query, database: str | None = None, user_id: int | None = None):
    """convert natural language to an optimised SQL query."""
    generated = generate_sql_options(nl_query, database=database, user_id=user_id)
    if "error" in generated:
        return generated
    queries = generated.get("queries", [])
    return queries[0]["sql"] if queries else {"error": "No SQL query was generated."}


def generate_sql_options(nl_query, database: str | None = None, user_id: int | None = None):
    """Generate SQL with local Ollama or Groq and attach analysis."""
    if AI_PROVIDER.lower() not in {"local", "groq"}:
        return {"error": "Unsupported AI_PROVIDER. Set AI_PROVIDER=local or AI_PROVIDER=groq."}

    if database:
        if not validate_database_name(database):
            return {"error": f"Database '{database}' is not accessible with the configured MySQL credentials."}
        set_active_database(database)

    health = check_ollama_health()
    if not health["ok"]:
        return {"error": health["error"]}

    schema_support = schema_supports_request(nl_query, database)
    if not schema_support["ok"]:
        return {"error": schema_support["error"]}

    intent = detect_request_intent(nl_query)
    try:
        terms = re.findall(r"\b[A-Za-z][A-Za-z0-9_]*\b", nl_query)
        schema_text = schema_as_prompt_text(terms, database=database)
    except SQLAlchemyError as e:
        return {"error": f"Database schema lookup failed: {str(e)}"}

    prompt = f"""
You are an expert SQL query generator.

Your task is to convert the user's natural-language question into valid {get_database_dialect()} SQL.

DATABASE DIALECT:
{get_database_dialect()}

DETECTED INTENT:
Operation: {intent["operation"]}
Concepts: {", ".join(intent["concepts"]) if intent["concepts"] else "none"}

DATABASE SCHEMA:
{schema_text}

USER QUESTION:
{nl_query}

Rules:
1. Return valid JSON only.
2. JSON shape: {{"answerable": true, "reason": "", "queries": [{{"sql": "SELECT ...;", "description": "short reason this option is useful"}}]}}
3. If the schema cannot answer the request, return: {{"answerable": false, "reason": "clear reason based on missing schema attributes", "queries": []}}
4. Generate one high-quality query for unambiguous requests.
5. Generate two or three alternatives only when there are meaningfully different interpretations or approaches.
6. Do not use markdown code fences.
7. Use only tables and columns that exist in the provided schema.
8. Generate syntactically valid {get_database_dialect()} SQL.
9. Do not invent columns, tables, relationships, or data types.
10. Do not infer age from unrelated dates unless the schema has an explicit age or birth-date column.
11. Generate CREATE, ALTER, DROP, TRUNCATE, or index DDL only when the user explicitly asks for schema changes.
12. Prefer read-only SQL unless the user's request clearly asks to modify data or schema.
"""
    try:
        raw_content = OLLAMA_SERVICE.generate(prompt)
        parsed = parse_ollama_generation(raw_content)
        if not parsed.get("answerable", True):
            return {"error": parsed.get("reason") or "The current database schema cannot answer this request reliably."}

        generated_queries = parsed.get("queries", [])
        if not generated_queries:
            return {"error": "SQL generation failed. LLM did not return a usable SQL query."}

        queries = []
        seen_sql = set()
        for index, query in enumerate(generated_queries[:3], start=1):
            sql_query = clean_sql_output(query.get("sql", ""))
            if not sql_query or sql_query.lower() in seen_sql:
                continue
            validation = validate_sql_query(sql_query, database)
            if not validation.get("valid"):
