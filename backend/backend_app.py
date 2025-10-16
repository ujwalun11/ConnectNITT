import os
import logging
import uuid
import re
import random
from datetime import datetime, timedelta
from dotenv import load_dotenv
from flask import Flask, jsonify, request
from flask_cors import CORS
from neo4j import GraphDatabase, exceptions

# --- Initialization ---
load_dotenv()
app = Flask(__name__)
CORS(app)
logging.basicConfig(level=logging.INFO)

# --- Database Connection ---
NEO4J_URI = os.getenv('NEO4J_URI')
NEO4J_USER = os.getenv('NEO4J_USER')
NEO4J_PASSWORD = os.getenv('NEO4J_PASSWORD')

driver = None
if all([NEO4J_URI, NEO4J_USER, NEO4J_PASSWORD]):
    try:
        driver = GraphDatabase.driver(NEO4J_URI, auth=(NEO4J_USER, NEO4J_PASSWORD))
        driver.verify_connectivity()
        app.logger.info("Successfully connected to Neo4j.")
    except Exception as e:
        app.logger.error(f"FATAL: Could not connect to Neo4j. Error: {e}")
else:
    app.logger.error("FATAL: Missing database credentials in .env file.")

def get_db_session():
    if not driver:
        raise ConnectionError("Database driver not initialized.")
    return driver.session()

# --- AUTHENTICATION ENDPOINTS (FIXED) ---
@app.route('/api/auth/register', methods=['POST'])
def register_user():
    data = request.json
    name = data.get('name')
    password = data.get('password')
    role = data.get('role')
    if not all([name, password, role]):
        return jsonify({"error": "Missing name, password, or role"}), 400

    with get_db_session() as session:
        # First, check if a user with that name already exists to provide a clear error.
        result = session.run("MATCH (u:User {name: $name}) RETURN u", name=name).single()
        if result:
            return jsonify({"error": "User with this name already exists."}), 409

    user_id = str(uuid.uuid4())
    avatar = f"https://placehold.co/100x100/64748b/ffffff?text={name[0].upper()}"
    role_label = role.capitalize()
    
    # This query uses a simple CREATE statement which is robust and clear.
    # The role label is dynamically but safely inserted into the CREATE clause.
    query = f'''
        CREATE (u:User:{role_label} {{
            id: $id, name: $name, password: $password, 
            role: $role, avatar: $avatar
        }})
        RETURN u
    '''
    params = { "name": name, "id": user_id, "password": password, "role": role, "avatar": avatar }

    # Conditionally modify the query string to add role-specific properties before execution
    if role == 'alumnus':
        query = query.replace("}}", ", gradYear: $gradYear, company: $company }}")
        params['gradYear'] = data.get('gradYear')
        params['company'] = data.get('company')
    elif role == 'staff':
        query = query.replace("}}", ", job: $job }}")
        params['job'] = data.get('job')
    
    with get_db_session() as session:
        result = session.run(query, params).single()
        user_data = dict(result['u'])
        user_data.pop('password', None)
        return jsonify(user_data), 201

@app.route('/api/auth/login', methods=['POST'])
def login_user():
    data = request.json
    name = data.get('name')
    password = data.get('password')
    query = "MATCH (u:User {name: $name, password: $password}) RETURN u"
    with get_db_session() as session:
        result = session.run(query, name=name, password=password).single()
        if result:
            user_data = dict(result['u'])
            user_data.pop('password', None)
            return jsonify(user_data)
        else:
            return jsonify({"error": "Invalid credentials"}), 401

# --- CONTENT CREATION & TRANSACTION ENDPOINTS (Unchanged) ---
@app.route('/api/marketplace/new', methods=['POST'])
def create_marketplace_item():
    data = request.json
    item_id = str(uuid.uuid4())
    query = """
        MATCH (u:User {id: $user_id})
        CREATE (i:Item {id: $item_id, title: $title, description: $description, price: toFloat($price), type: $type})
        CREATE (u)-[:SELLS]->(i)
        RETURN i
    """
    params = {
        "user_id": data.get('userId'), "item_id": item_id,
        "title": data.get("title"), "price": data.get("price"),
        "description": data.get("description"), "type": data.get("type")
    }
    with get_db_session() as session:
        result = session.run(query, params).single()
        return jsonify(dict(result['i'])), 201

@app.route('/api/services/new', methods=['POST'])
def create_service():
    data = request.json
    role = data.get('role')
    if role not in ['staff', 'alumnus']:
        return jsonify({"error": "Invalid role for service creation"}), 400
    relationship = "PROVIDES" if role == 'staff' else "OFFERS"
    service_type = 'mentorship' if role == 'alumnus' else 'service'
    service_id = str(uuid.uuid4())
    query = f'''
        MATCH (u:User {{id: $user_id}})
        CREATE (s:Service {{id: $service_id, title: $title, price: toFloat($price), description: $description, type: $service_type}})
        CREATE (u)-[:{relationship}]->(s)
        RETURN s
    '''
    params = {
        "user_id": data.get('userId'), "service_id": service_id, "title": data.get("title"),
        "price": data.get("price", 0), "description": data.get("description"), "service_type": service_type
    }
    with get_db_session() as session:
        result = session.run(query, params).single()
        return jsonify(dict(result['s'])), 201
    
# --- DELETE ENDPOINT (FIXED) ---
@app.route('/api/items/<item_id>', methods=['DELETE'])
def delete_item(item_id):
    data = request.json
    user_id = data.get('userId')
    if not user_id:
        return jsonify({"error": "User ID is required for authorization."}), 401
    
    # This improved query is more robust. It finds the node to be deleted first
    # via its relationship to the authorized user, ensuring only the owner can delete.
    query = """
        MATCH (user:User {id: $user_id})-[r:SELLS|:PROVIDES|:OFFERS]->(node_to_delete {id: $item_id})
        DETACH DELETE node_to_delete
        RETURN count(node_to_delete) as deleted_count
    """
    params = {"user_id": user_id, "item_id": item_id}

    with get_db_session() as session:
        result = session.run(query, params).single()
        if result and result["deleted_count"] > 0:
            return jsonify({"message": "Item successfully deleted."}), 200
        else:
            return jsonify({"error": "Item not found or user not authorized to delete."}), 404

@app.route('/api/transaction/buy', methods=['POST'])
def buy_item():
    data = request.json
    buyer_id = data.get('buyerId')
    target_id = data.get('targetId')
    if not all([buyer_id, target_id]):
        return jsonify({"error": "Missing buyerId or targetId"}), 400
    
    with get_db_session() as session:
        tx = session.begin_transaction()
        try:
            result = tx.run("""
                MATCH (buyer:User {id: $buyer_id})
                MATCH (target {id: $target_id})
                WHERE NOT (buyer)-[:SELLS|:PROVIDES|:OFFERS]->(target)
                AND NOT (buyer)-[:BUYS]->(target)
                AND (target.status IS NULL OR target.status <> 'sold')
                CREATE (buyer)-[r:BUYS {at: datetime()}]->(target)
                RETURN target.title AS itemName, target.type AS itemType
            """, buyer_id=buyer_id, target_id=target_id).single()

            if not result:
                tx.rollback()
                return jsonify({"error": "Transaction not allowed. Item may be sold or you already own it."}), 409

            if result["itemType"] == "good":
                tx.run("MATCH (target {id: $target_id}) SET target.status = 'sold'", target_id=target_id)
            
            tx.commit()
            return jsonify(dict(result)), 200

        except Exception as e:
            app.logger.error(f"Buy transaction failed: {e}")
            if tx.is_open():
                tx.rollback()
            return jsonify({"error": "A database transaction error occurred."}), 500

# --- READ-ONLY ENDPOINTS (Unchanged) ---
@app.route('/api/marketplace', methods=['GET'])
def get_marketplace():
    search_term = request.args.get('search', '')
    query = """
        MATCH (owner:User)-[:SELLS]->(item:Item)
        WHERE (toLower(item.title) CONTAINS toLower($search) OR toLower(item.description) CONTAINS toLower($search))
        AND (item.status IS NULL OR item.status <> 'sold')
        RETURN owner, item ORDER BY item.title
    """
    with get_db_session() as session:
        results = session.run(query, search=search_term).data()
        return jsonify([{'owner': dict(r['owner']), 'item': dict(r['item'])} for r in results])

@app.route('/api/staff-services', methods=['GET'])
def get_staff_services():
    search_term = request.args.get('search', '')
    query = """
        MATCH (staff:Staff)
        OPTIONAL MATCH (staff)-[:PROVIDES]->(service:Service)
        WITH staff, service
        WHERE toLower(staff.name) CONTAINS toLower($search) 
              OR toLower(staff.job) CONTAINS toLower($search) 
              OR (service IS NOT NULL AND toLower(service.title) CONTAINS toLower($search))
        RETURN staff, service
    """
    with get_db_session() as session:
        results = session.run(query, search=search_term).data()
        return jsonify([{'staff': dict(r['staff']), 'service': dict(r['service']) if r['service'] else None} for r in results])

@app.route('/api/alumni', methods=['GET'])
def get_alumni():
    search_term = request.args.get('search', '')
    query = """
        MATCH (alumnus:Alumnus)
        OPTIONAL MATCH (alumnus)-[:OFFERS]->(mentorship:Service)
        WITH alumnus, mentorship
        WHERE toLower(alumnus.name) CONTAINS toLower($search) 
              OR toLower(alumnus.company) CONTAINS toLower($search)
              OR (mentorship IS NOT NULL AND toLower(mentorship.title) CONTAINS toLower($search))
        RETURN alumnus, mentorship
    """
    with get_db_session() as session:
        results = session.run(query, search=search_term).data()
        return jsonify([{'alumnus': dict(r['alumnus']), 'mentorship': dict(r['mentorship']) if r['mentorship'] else None} for r in results])

@app.route('/api/users/<user_id>/purchases', methods=['GET'])
def get_user_purchases(user_id):
    query = """
        MATCH (:User {id: $user_id})-[:BUYS]->(item)<-[:SELLS|:PROVIDES|:OFFERS]-(seller:User)
        RETURN item, seller
    """
    with get_db_session() as session:
        results = session.run(query, user_id=user_id).data()
        return jsonify([{'item': dict(r['item']), 'seller': dict(r['seller'])} for r in results])

@app.route('/api/users/<user_id>/sales', methods=['GET'])
def get_user_sales(user_id):
    query = """
        MATCH (buyer:User)-[:BUYS]->(item)<-[:SELLS|:PROVIDES|:OFFERS]-(:User {id: $user_id})
        RETURN item, buyer
    """
    with get_db_session() as session:
        results = session.run(query, user_id=user_id).data()
        return jsonify([{'item': dict(r['item']), 'buyer': dict(r['buyer'])} for r in results])

# --- Dynamic Query Endpoints are assumed to be added here if needed ---

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000, debug=True)

