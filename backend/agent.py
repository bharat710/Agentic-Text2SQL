import os
from typing import TypedDict, Annotated, List, Dict, Any, Union
import operator
from langchain_openai import ChatOpenAI
from langchain_core.messages import SystemMessage, HumanMessage
from langgraph.graph import StateGraph, END
from sqlalchemy import text, inspect
from flask import current_app
from database import db

# Define the State
class AgentState(TypedDict):
    question: str
    schema: str
    sql_query: str
    query_results: List[Dict[str, Any]]
    error_message: str
    iterations: int
    summary: str

# Helper to get schema
def get_database_schema():
    with current_app.app_context():
        inspector = inspect(db.engine)
        table_names = inspector.get_table_names()
        schema_info = []
        for table in table_names:
            columns = inspector.get_columns(table)
            col_desc = ", ".join([f"{col['name']} ({col['type']})" for col in columns])
            schema_info.append(f"Table: {table}\nColumns: {col_desc}")
        return "\n\n".join(schema_info)

# Nodes
def schema_explorer_node(state: AgentState):
    print("---SCHEMA EXPLORER---")
    schema = get_database_schema()
    return {"schema": schema}

def query_generator_node(state: AgentState):
    print("---QUERY GENERATOR---")
    llm = ChatOpenAI(model="gpt-4", temperature=0)
    
    schema = state["schema"]
    question = state["question"]
    
    prompt = f"""You are an intelligent SQL expert. 
    Given the following database schema:
    {schema}
    
    Generate a SQL query to answer the user's question: "{question}"
    
    IMPORTANT:
    - Output ONLY the SQL query. No markdown, no explanations.
    - Do not end with a semicolon if possible, or ensure it's compatible with SQLAlchemy.
    """
    
    response = llm.invoke([HumanMessage(content=prompt)])
    sql_query = response.content.strip().replace("```sql", "").replace("```", "").strip()
    return {"sql_query": sql_query, "iterations": 0, "error_message": ""}

def sql_executor_node(state: AgentState):
    print("---SQL EXECUTOR---")
    query = state["sql_query"]
    try:
        # We assume we are inside a flask app context when this runs
        result = db.session.execute(text(query))
        
        # Determine columns
        if result.cursor:
            keys = result.keys()
        else:
            # For some drivers/configurations
            keys = []
            
        rows = result.fetchall()
        
        # Convert to list of dicts
        results_list = []
        for row in rows:
            row_dict = {}
            for idx, key in enumerate(keys):
                row_dict[key] = row[idx]
            results_list.append(row_dict)
            
        return {"query_results": results_list, "error_message": ""}
        
    except Exception as e:
        return {"error_message": str(e), "query_results": []}

def error_corrector_node(state: AgentState):
    print("---ERROR CORRECTOR---")
    llm = ChatOpenAI(model="gpt-4", temperature=0)
    
    query = state["sql_query"]
    error = state["error_message"]
    schema = state["schema"]
    
    prompt = f"""The following SQL query failed:
    {query}
    
    Error message:
    {error}
    
    Schema:
    {schema}
    
    Correct the SQL query. Output ONLY the SQL.
    """
    
    response = llm.invoke([HumanMessage(content=prompt)])
    sql_query = response.content.strip().replace("```sql", "").replace("```", "").strip()
    
    return {"sql_query": sql_query, "iterations": state["iterations"] + 1}

def summarizer_node(state: AgentState):
    print("---SUMMARIZER---")
    llm = ChatOpenAI(model="gpt-4", temperature=0)
    
    question = state["question"]
    results = state["query_results"]
    
    if len(results) > 50:
         data_summary = f"Top 50 results: {results[:50]}"
    else:
        data_summary = str(results)
        
    prompt = f"""User Question: {question}
    
    Data Retrieved:
    {data_summary}
    
    Summarize the data to answer the question in a natural, human-readable sentence.
    """
    
    response = llm.invoke([HumanMessage(content=prompt)])
    return {"summary": response.content}

def should_continue(state: AgentState):
    if state["error_message"]:
        if state["iterations"] >= 3:
            return "summarize" # Give up and summarize (or maybe fail?) - Plan says summarize or maybe error handling. 
            # If we give up, we probably have empty results. Let's send to summarizer which will say "I couldn't get data".
        return "correct"
    return "summarize"

# Build Graph
workflow = StateGraph(AgentState)

workflow.add_node("schema_explorer", schema_explorer_node)
workflow.add_node("query_generator", query_generator_node)
workflow.add_node("sql_executor", sql_executor_node)
workflow.add_node("error_corrector", error_corrector_node)
workflow.add_node("summarizer", summarizer_node)

workflow.set_entry_point("schema_explorer")
workflow.add_edge("schema_explorer", "query_generator")
workflow.add_edge("query_generator", "sql_executor")

workflow.add_conditional_edges(
    "sql_executor",
    should_continue,
    {
        "correct": "error_corrector",
        "summarize": "summarizer"
    }
)

workflow.add_edge("error_corrector", "sql_executor")
workflow.add_edge("summarizer", END)

agent_app = workflow.compile()
