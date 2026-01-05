from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
import json
import logging

_logger = logging.getLogger(__name__)


class PtgDataSyncDbEngine(models.Model):
    _name = "ptg_data_sync.db_engine"
    _description = "Database Engine Configuration"
    _rec_name = "name"

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    engine_type = fields.Selection([
        ("firestore", "Firestore"),
        ("mongodb", "MongoDB"),
        ("postgresql", "PostgreSQL"),
        ("mysql", "MySQL"),
        ("sqlserver", "SQL Server"),
    ], required=True)
    
    # SQL Database fields (PostgreSQL, MySQL, SQL Server)
    host = fields.Char(string="Host")
    port = fields.Integer(string="Port")
    database = fields.Char(string="Database Name")
    username = fields.Char(string="Username")
    password = fields.Char(string="Password")
    
    # NoSQL/Cloud Database fields (MongoDB, Firestore)
    connection_string = fields.Char(string="Connection String")
    config_json = fields.Text(string="Configuration JSON")
    
    @api.onchange('engine_type')
    def _onchange_engine_type(self):
        """Set default ports based on engine type"""
        if self.engine_type == 'postgresql':
            self.port = 5432
        elif self.engine_type == 'mysql':
            self.port = 3306
        elif self.engine_type == 'sqlserver':
            self.port = 1433
        elif self.engine_type == 'mongodb':
            self.port = 27017
    
    def _test_pyodbc_connection(self):
        """Test connection using pyodbc for SQL databases"""
        self.ensure_one()
        
        try:
            import pyodbc
        except ImportError:
            raise UserError("pyodbc library is not installed. Please install it: pip install pyodbc")
        
        if not all([self.host, self.database, self.username, self.password]):
            raise ValidationError("Host, Database, Username, and Password are required for SQL connections")
        
        try:
            if self.engine_type == 'postgresql':
                # PostgreSQL connection string
                conn_str = f"DRIVER={{PostgreSQL Unicode}};SERVER={self.host};PORT={self.port or 5432};DATABASE={self.database};UID={self.username};PWD={self.password}"
                
            elif self.engine_type == 'mysql':
                # MySQL connection string
                conn_str = f"DRIVER={{MySQL ODBC 8.0 Unicode Driver}};SERVER={self.host};PORT={self.port or 3306};DATABASE={self.database};UID={self.username};PWD={self.password}"
                
            elif self.engine_type == 'sqlserver':
                # SQL Server connection string
                conn_str = f"DRIVER={{ODBC Driver 17 for SQL Server}};SERVER={self.host},{self.port or 1433};DATABASE={self.database};UID={self.username};PWD={self.password}"
            
            else:
                raise ValidationError(f"Unsupported engine type for pyodbc: {self.engine_type}")
            
            _logger.info(f"Testing connection to {self.engine_type}: {self.host}:{self.port}/{self.database}")
            
            # Try to connect
            conn = pyodbc.connect(conn_str, timeout=10)
            cursor = conn.cursor()
            
            # Test query
            cursor.execute("SELECT 1")
            cursor.fetchone()
            
            cursor.close()
            conn.close()
            
            return True, f"Successfully connected to {self.engine_type} database: {self.database}"
            
        except pyodbc.Error as e:
            error_msg = str(e)
            _logger.error(f"Connection failed: {error_msg}")
            return False, f"Connection failed: {error_msg}"
        except Exception as e:
            error_msg = str(e)
            _logger.error(f"Unexpected error: {error_msg}")
            return False, f"Unexpected error: {error_msg}"
    
    def _test_mongodb_connection(self):
        """Test connection to MongoDB"""
        self.ensure_one()
        
        try:
            from pymongo import MongoClient
        except ImportError:
            raise UserError("pymongo library is not installed. Please install it: pip install pymongo")
        
        try:
            # Use connection_string if provided, otherwise build from components
            if self.connection_string:
                client = MongoClient(self.connection_string, serverSelectionTimeoutMS=10000)
            else:
                if not all([self.host, self.database]):
                    raise ValidationError("Host and Database are required for MongoDB connection")
                
                # Build connection string
                if self.username and self.password:
                    conn_str = f"mongodb://{self.username}:{self.password}@{self.host}:{self.port or 27017}/{self.database}"
                else:
                    conn_str = f"mongodb://{self.host}:{self.port or 27017}/{self.database}"
                
                client = MongoClient(conn_str, serverSelectionTimeoutMS=10000)
            
            _logger.info(f"Testing MongoDB connection: {self.host}:{self.port}")
            
            # Test connection by getting server info
            client.server_info()
            
            # Test database access
            db = client[self.database] if self.database else client.get_database()
            collections = db.list_collection_names()
            
            client.close()
            
            return True, f"Successfully connected to MongoDB. Database: {self.database}, Collections: {len(collections)}"
            
        except Exception as e:
            error_msg = str(e)
            _logger.error(f"MongoDB connection failed: {error_msg}")
            return False, f"MongoDB connection failed: {error_msg}"
    
    def _test_firestore_connection(self):
        """Test connection to Firestore using firebase-admin"""
        self.ensure_one()
        
        try:
            import firebase_admin
            from firebase_admin import credentials, firestore
        except ImportError:
            raise UserError("firebase-admin library is not installed. Please install it: pip install firebase-admin")
        
        if not self.config_json:
            raise ValidationError("Configuration JSON is required for Firestore connection")
        
        try:
            # Parse config JSON
            config_dict = json.loads(self.config_json)
            
            _logger.info(f"Testing Firestore connection for project: {config_dict.get('project_id', 'Unknown')}")
            
            # Create a unique app name for this test
            app_name = f"test_firestore_{self.id}_{self.env.uid}"
            
            # Delete existing app if exists
            try:
                existing_app = firebase_admin.get_app(app_name)
                firebase_admin.delete_app(existing_app)
            except ValueError:
                pass
            
            # Initialize Firebase app with credentials
            cred = credentials.Certificate(config_dict)
            app = firebase_admin.initialize_app(cred, name=app_name)
            
            project_id = config_dict.get('project_id', 'Unknown')
            
            # Clean up
            firebase_admin.delete_app(app)
            
            return True, f"Successfully connected to Firestore. Project: {project_id}."
            
        except json.JSONDecodeError as e:
            error_msg = f"Invalid JSON configuration: {str(e)}"
            _logger.error(error_msg)
            return False, error_msg
        except Exception as e:
            error_msg = str(e)
            _logger.error(f"Firestore connection failed: {error_msg}")
            
            # Clean up on error
            try:
                firebase_admin.delete_app(firebase_admin.get_app(app_name))
            except:
                pass
            
            return False, f"Firestore connection failed: {error_msg}"
    
    def test_connection(self):
        """Test connection to the database engine"""
        self.ensure_one()
        
        try:
            if self.engine_type in ['postgresql', 'mysql', 'sqlserver']:
                success, message = self._test_pyodbc_connection()
                
            elif self.engine_type == 'mongodb':
                success, message = self._test_mongodb_connection()
                
            elif self.engine_type == 'firestore':
                success, message = self._test_firestore_connection()
                
            else:
                raise ValidationError(f"Unsupported engine type: {self.engine_type}")
            
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Connection Test - Success' if success else 'Connection Test - Failed',
                    'message': message,
                    'type': 'success' if success else 'danger',
                    'sticky': not success,
                }
            }
            
        except (UserError, ValidationError) as e:
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Connection Test - Error',
                    'message': str(e),
                    'type': 'danger',
                    'sticky': True,
                }
            }
        except Exception as e:
            _logger.exception("Unexpected error during connection test")
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Connection Test - Error',
                    'message': f'Unexpected error: {str(e)}',
                    'type': 'danger',
                    'sticky': True,
                }
            }

