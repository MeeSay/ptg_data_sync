from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools.safe_eval import safe_eval
import json
import logging
import datetime

_logger = logging.getLogger(__name__)

class ConsDataSyncJobOutbound(models.Model):
    _name = "ptg_data_sync.job_outbound"
    _description = "Sync Job: Odoo → Engine"
    _rec_name = "name"
    _inherit = ['mail.thread', 'mail.activity.mixin']

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    engine_id = fields.Many2one("ptg_data_sync.db_engine", required=True, ondelete="cascade")
    model_id = fields.Many2one("ir.model", string="Odoo Model", required=True, ondelete="cascade")
    dest_collection = fields.Char(string="Destination Collection/Table")
    domain_filter = fields.Char(string="Domain Filter")
    fields_mapping = fields.Json(string="Fields Mapping")
    batch_size = fields.Integer(default=500)
    state = fields.Selection([
        ("idle", "Idle"),
        ("running", "Running"),
        ("error", "Error"),
        ("done", "Done")
    ], default="idle", tracking=True)
    last_run = fields.Datetime(tracking=True)
    last_error = fields.Text(tracking=True)
    
    # Cron fields
    cron_id = fields.Many2one("ir.cron", string="Scheduled Action", readonly=True, ondelete="set null")
    cron_active = fields.Boolean(related="cron_id.active", string="Cron Active", readonly=True)
    
    # Field mapping items
    item_ids = fields.One2many("ptg_data_sync.job_item", "outbound_id", string="Field Mappings")

    # Conversion tags for data transformation
    conversion_tag_ids = fields.Many2many("ptg_data_sync.conversion_tag", string="Conversion Tags")
    
    def action_run_now(self):
        for rec in self:
            rec._run_outbound()
            if not rec.cron_id:
                rec.action_init_cron()
        return True

    def action_init_cron(self):
        """Initialize or update cron for this job"""
        self.ensure_one()
        
        IrCron = self.env['ir.cron']
        
        if self.cron_id:
            # Update existing cron
            self.cron_id.write({
                'name': f'Sync Outbound: {self.name}',
                'model_id': self.env.ref('ptg_data_sync.model_ptg_data_sync_job_outbound').id,
                'state': 'code',
                'code': f'model.browse({self.id}).action_run_now()',
                'interval_number': 1,
                'interval_type': 'hours',
                'numbercall': -1,
                'active': True,
            })
        else:
            # Create new cron
            cron = IrCron.create({
                'name': f'Sync Outbound: {self.name}',
                'model_id': self.env.ref('ptg_data_sync.model_ptg_data_sync_job_outbound').id,
                'state': 'code',
                'code': f'model.browse({self.id}).action_run_now()',
                'interval_number': 1,
                'interval_type': 'hours',
                'numbercall': -1,
                'active': True,
                'user_id': self.env.user.id,
            })
            self.cron_id = cron
        
        return True

    def _run_outbound(self):
        """
        Sync Odoo records to external engine (Firestore/MongoDB/SQL)
        """
        self.ensure_one()
        
        try:
            self.write({
                'state': 'running',
                'last_error': False,
            })
            self.env.cr.commit()
            
            # Get target model
            if not self.model_id:
                raise ValidationError("Odoo Model is required")
            
            target_model = self.env[self.model_id.model]
            
            # Parse domain filter
            domain = safe_eval(self.domain_filter or '[]')
            
            # Add write_date filter based on last_run (only sync changed records)
            # if self.last_run and 'write_date' in target_model._fields:
            #     domain = domain + [('write_date', '>=', self.last_run)]
            #     _logger.info(f"[Outbound {self.name}] Filtering records with write_date >= {self.last_run}")
            
            # Get records
            records = target_model.search(domain, limit=self.batch_size)
            
            if not records:
                self.write({
                    'state': 'done',
                    'last_run': fields.Datetime.now(),
                    'last_error': False,
                })
                return {
                    'type': 'ir.actions.client',
                    'tag': 'display_notification',
                    'params': {
                        'title': 'Sync Complete',
                        'message': 'No records found to sync',
                        'type': 'info',
                    }
                }
            
            _logger.info(f"[Outbound {self.name}] Found {len(records)} records to sync")
            
            # Route to appropriate sync method based on engine type
            if self.engine_id.engine_type == 'firestore':
                synced_count = self._sync_to_firestore(records)
            elif self.engine_id.engine_type == 'mongodb':
                synced_count = self._sync_to_mongodb(records)
            elif self.engine_id.engine_type in ['postgresql', 'mysql', 'sqlserver']:
                synced_count = self._sync_to_sql(records)
            else:
                raise ValidationError(f"Unsupported engine type: {self.engine_id.engine_type}")
            
            # Update job status
            self.write({
                'state': 'done',
                'last_run': fields.Datetime.now(),
                'last_error': False,
            })
            
            _logger.info(f"[Outbound {self.name}] Successfully synced {synced_count} records")
            
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Sync Complete',
                    'message': f'Successfully synced {synced_count} records to {self.engine_id.name}',
                    'type': 'success',
                }
            }
            
        except Exception as e:
            error_msg = str(e)
            _logger.exception(f"[Outbound {self.name}] Sync failed: {error_msg}")
            
            self.write({
                'state': 'error',
                'last_run': fields.Datetime.now(),
                'last_error': error_msg,
            })
            
            # Post error message to chatter
            self.message_post(
                body=f"<p><strong>❌ Sync Failed</strong></p><p>Error: {error_msg}</p>",
                subject="Sync Error",
                message_type='notification',
                subtype_xmlid='mail.mt_note',
            )
            
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Sync Failed',
                    'message': error_msg,
                    'type': 'danger',
                    'sticky': True,
                }
            }
    
    def _convert_firestore_safe(self, value):
        """Convert Odoo values to Firestore-compatible formats."""
        if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
            # Convert date -> datetime (00:00:00)
            return datetime.datetime.combine(value, datetime.time.min)
        elif isinstance(value, (list, tuple)):
            return [self._convert_firestore_safe(v) for v in value]
        elif isinstance(value, dict):
            return {k: self._convert_firestore_safe(v) for k, v in value.items()}
        elif hasattr(value, '_name'):
            # Recordset: return id(s)
            return value.id if len(value) == 1 else value.ids
        return value

    def _prepare_record_data(self, record):
        """
        Prepare record data for sync using item_ids or fields_mapping
        Priority: item_ids > fields_mapping
        """
        self.ensure_one()
        
        data = {}
        
        # Use item_ids if available
        if self.item_ids:
            for item in self.item_ids.filtered(lambda i: i.status == 'active'):
                try:
                    # Get value using item's get_value method
                    value = item.get_value(direction='outbound', odoo_record=record)
                    data[item.dest_field] = value
                except Exception as e:
                    _logger.warning(f"Failed to map field {item.src_field}: {e}")
                    data[item.dest_field] = None
        
        # Fallback to JSON mapping (supports nested object mapping)
        elif self.fields_mapping:
            mapping = json.loads(self.fields_mapping) or {}
            print(mapping)
            for src_field, dest_config in mapping.items():
                try:
                    # Resolve source field value
                    value = record
                    for part in src_field.split('.'):
                        if hasattr(value, part):
                            value = getattr(value, part)
                        else:
                            value = None
                            break
                    
                    _logger.info(f"[SYNC DEBUG] Field: {src_field}, Value: {value}, Type: {type(value)}")
                    
                    # Determine destination key name
                    # If dest_config is a string, that's the destination field name
                    # If dest_config is a dict, we'll use the src_field as dest key (keeping existing behavior)
                    dest_key = dest_config if isinstance(dest_config, str) else src_field

                    # Determine the actual field name on the record (last part of dotted path)
                    field_name = src_field.split('.')[-1]
                    field_type = None
                    if field_name in record._fields:
                        field_type = record._fields[field_name].type
                        _logger.info(f"[SYNC DEBUG] Field type: {field_type}")

                    # Check if dest_config is a nested object mapping
                    if isinstance(dest_config, dict):
                        # Advanced mapping: create nested object or array of objects
                        # Example Many2one: "category_id": {"cate_id": "id", "cate_name": "name"}
                        # Example Many2many: "category_ids": {"id": "id", "slug": "slug", "name": "name"}

                        if value and hasattr(value, '_name'):
                            _logger.info(f"[SYNC DEBUG] Value is recordset, length: {len(value)}")
                            is_x2many = field_type in ['many2many', 'one2many']

                            if is_x2many:
                                # Many2many/One2many: array of nested objects
                                nested_array = []
                                for rec_item in value:
                                    nested_obj = {}
                                    for nested_dest_key, src_attr in dest_config.items():
                                        try:
                                            attr_value = getattr(rec_item, src_attr, None)
                                            # Convert recordset to id(s) if necessary
                                            if hasattr(attr_value, '_name'):
                                                attr_value = attr_value.id if len(attr_value) == 1 else attr_value.ids
                                            nested_obj[nested_dest_key] = attr_value
                                        except Exception as e:
                                            _logger.warning(f"Failed to resolve {src_field}.{src_attr}: {e}")
                                            nested_obj[nested_dest_key] = None
                                    nested_array.append(nested_obj)
                                data[dest_key] = nested_array
                            else:
                                # Many2one: single nested object
                                nested_obj = {}
                                for nested_dest_key, src_attr in dest_config.items():
                                    try:
                                        attr_value = getattr(value, src_attr, None)
                                        if hasattr(attr_value, '_name'):
                                            attr_value = attr_value.id if len(attr_value) == 1 else attr_value.ids
                                        nested_obj[nested_dest_key] = attr_value
                                    except Exception as e:
                                        _logger.warning(f"Failed to resolve {src_field}.{src_attr}: {e}")
                                        nested_obj[nested_dest_key] = None
                                data[dest_key] = nested_obj if nested_obj else None
                        else:
                            # Empty recordset: return [] for x2many or None for many2one
                            _logger.info(f"[SYNC DEBUG] Value is empty or not recordset. Value: {value}, field_type: {field_type}")
                            is_x2many = field_type in ['many2many', 'one2many']
                            data[dest_key] = [] if is_x2many else None
                    else:
                        # Simple mapping: dest_config is a string -> src_field -> dest_key
                        # Convert recordset to id/ids based on field type
                        if hasattr(value, '_name'):
                            is_x2many = field_type in ['many2many', 'one2many']
                            if is_x2many:
                                value = value.ids if value else []
                            else:
                                value = value.id if len(value) == 1 else value.ids
                        data[dest_key] = value
                        
                except Exception as e:
                    _logger.warning(f"Failed to map field {src_field}: {e}")
                    # Use dest_config as key if it's string, else src_field
                    dest_key = dest_config if isinstance(dest_config, str) else src_field
                    data[dest_key] = None
        
        # If no mapping, use all fields
        else:
            for field_name in record._fields.keys():
                if field_name not in ['__last_update', 'display_name']:
                    try:
                        value = getattr(record, field_name)
                        # Convert recordset to id/ids based on field type
                        if hasattr(value, '_name'):
                            field_type = record._fields[field_name].type
                            if field_type in ['many2many', 'one2many']:
                                # For x2many fields: return array of ids
                                value = value.ids if value else []
                            else:
                                # For many2one fields: return single id or False
                                value = value.id if len(value) == 1 else value.ids
                        data[field_name] = value
                    except Exception:
                        pass
        
        # Convert data to Firestore-safe format
        safe_data = {k: self._convert_firestore_safe(v) for k, v in data.items()}
        print(safe_data)
        return safe_data
    
    def _sync_to_firestore(self, records):
        """Sync records to Firestore"""
        self.ensure_one()
        print("Syncing records to Firestore...")
        try:
            import firebase_admin
            from firebase_admin import credentials, firestore
        except ImportError:
            raise UserError("firebase-admin library is not installed. Please install it: pip install firebase-admin")
        
        if not self.engine_id.config_json:
            raise ValidationError("Firestore configuration JSON is required")
        
        try:
            # Parse config
            config_dict = json.loads(self.engine_id.config_json)
            
            # Create unique app name
            app_name = f"sync_outbound_{self.id}_{self.env.uid}"
            
            # Delete existing app if exists
            try:
                existing_app = firebase_admin.get_app(app_name)
                firebase_admin.delete_app(existing_app)
            except ValueError:
                pass
            
            # Initialize Firebase
            cred = credentials.Certificate(config_dict)
            app = firebase_admin.initialize_app(cred, name=app_name)
            db = firestore.client(app)
            
            # Determine collection name (use model name or custom)
            collection_name = self.dest_collection
            collection_ref = db.collection(collection_name)
            
            synced_count = 0
            
            # Sync each record
            for record in records:
                try:
                    # Prepare data
                    data = self._prepare_record_data(record)
                    
                    # Use record ID as document ID
                    if self.conversion_tag_ids:
                        doc_id = "_".join(str(getattr(record, str(tag.name))) for tag in self.conversion_tag_ids)
                    else:
                        doc_id = str(record.id)
                    
                    # Set document (upsert)
                    collection_ref.document(doc_id).set(data, merge=True)
                    
                    synced_count += 1
                    
                    if synced_count % 100 == 0:
                        _logger.info(f"[Firestore] Synced {synced_count}/{len(records)} records")
                
                except Exception as e:
                    _logger.error(f"Failed to sync record {record.id}: {e}")
            
            # Cleanup
            firebase_admin.delete_app(app)
            
            return synced_count
            
        except json.JSONDecodeError as e:
            raise ValidationError(f"Invalid Firestore configuration JSON: {e}")
        except Exception as e:
            # Cleanup on error
            try:
                firebase_admin.delete_app(firebase_admin.get_app(app_name))
            except:
                pass
            raise
    
    def _sync_to_mongodb(self, records):
        """Sync records to MongoDB"""
        self.ensure_one()
        raise UserError("MongoDB sync not implemented yet")
    
    def _sync_to_sql(self, records):
        """Sync records to SQL database"""
        self.ensure_one()
        raise UserError("SQL sync not implemented yet")


class ConsDataSyncJobInbound(models.Model):
    _name = "ptg_data_sync.job_inbound"
    _description = "Sync Job: Engine → Odoo"
    _rec_name = "name"
    _inherit = ['mail.thread', 'mail.activity.mixin']

    name = fields.Char(required=True)
    active = fields.Boolean(default=True)
    engine_id = fields.Many2one("ptg_data_sync.db_engine", required=True, ondelete="cascade")
    target_model_id = fields.Many2one("ir.model", string="Target Odoo Model", required=True, ondelete="cascade")
    source_collection = fields.Char(string="Source Collection/Table")
    filter_domain = fields.Char(string="Filter Domain", help="Odoo-style domain filter, e.g.: [('state','=','new'),('active','=',True)]")
    fields_mapping = fields.Json(string="Fields Mapping")
    batch_size = fields.Integer(default=500)
    state = fields.Selection([
        ("idle", "Idle"),
        ("running", "Running"),
        ("error", "Error"),
        ("done", "Done")
    ], default="idle", tracking=True)
    last_run = fields.Datetime(tracking=True)
    last_error = fields.Text(tracking=True)
    
    # Cron fields
    cron_id = fields.Many2one("ir.cron", string="Scheduled Action", readonly=True, ondelete="set null")
    cron_active = fields.Boolean(related="cron_id.active", string="Cron Active", readonly=True)
    
    # Field mapping items
    item_ids = fields.One2many("ptg_data_sync.job_item", "inbound_id", string="Field Mappings")
    
    # Conversion tags for unique key generation
    conversion_tag_ids = fields.Many2many("ptg_data_sync.conversion_tag", 
                                          "inbound_conversion_tag_rel", 
                                          "job_id", "tag_id", 
                                          string="Conversion Tags",
                                          help="Tags to build conversion_id for record identification. E.g: _id,slug → <_id>_<slug>")

    def action_run_now(self):
        for rec in self:
            rec._run_inbound()
            if not rec.cron_id:
                rec.action_init_cron()
        return True
    
    def action_generate_model_code(self):
        """Generate Odoo model Python code from item_ids configuration"""
        self.ensure_one()
        
        if not self.item_ids:
            raise UserError("No field mapping items configured")
        
        # Get model name from target_model_id
        model_name = self.target_model_id.model if self.target_model_id else 'my.custom.model'
        class_name = ''.join(word.capitalize() for word in model_name.split('.'))
        
        # Build fields code
        fields_code = []
        for item in self.item_ids.sorted('z_order'):
            field_name = item.dest_field
            field_type = item.field_type or 'char'
            
            if field_type == 'many2one':
                if item.related_model:
                    fields_code.append(
                        f"    {field_name} = fields.Many2one('{item.related_model}', string='{field_name.replace('_', ' ').title()}')"
                    )
                else:
                    fields_code.append(f"    # {field_name} = fields.Many2one('res.partner', string='{field_name.replace('_', ' ').title()}')")
            elif field_type == 'integer':
                fields_code.append(f"    {field_name} = fields.Integer(string='{field_name.replace('_', ' ').title()}')")
            elif field_type == 'float':
                fields_code.append(f"    {field_name} = fields.Float(string='{field_name.replace('_', ' ').title()}')")
            elif field_type == 'boolean':
                fields_code.append(f"    {field_name} = fields.Boolean(string='{field_name.replace('_', ' ').title()}')")
            elif field_type == 'date':
                fields_code.append(f"    {field_name} = fields.Date(string='{field_name.replace('_', ' ').title()}')")
            elif field_type == 'datetime':
                fields_code.append(f"    {field_name} = fields.Datetime(string='{field_name.replace('_', ' ').title()}')")
            elif field_type == 'text':
                fields_code.append(f"    {field_name} = fields.Text(string='{field_name.replace('_', ' ').title()}')")
            else:  # char
                fields_code.append(f"    {field_name} = fields.Char(string='{field_name.replace('_', ' ').title()}')")
        
        # Add conversion_key field if conversion_tag_ids is configured
        if self.conversion_tag_ids:
            tag_names = ', '.join([f"'{tag.name}'" for tag in self.conversion_tag_ids])
            fields_code.append(f"    # Conversion key built from: {tag_names}")
            fields_code.append(f"    conversion_key = fields.Char(string='Conversion Key', index=True, help='Unique key for sync identification')")
        
        # Generate full model code
        model_code = f'''from odoo import api, fields, models

class {class_name}(models.Model):
    _name = '{model_name}'
    _description = '{model_name.replace('.', ' ').title()}'

{chr(10).join(fields_code)}
'''
        
        # Return as wizard or notification with code
        return {
            'type': 'ir.actions.act_window',
            'name': 'Generated Model Code',
            'res_model': 'ptg_data_sync.job_inbound',
            'res_id': self.id,
            'view_mode': 'form',
            'target': 'new',
            'context': {
                'default_last_error': model_code,  # Temporary display in last_error field
            },
            'flags': {
                'mode': 'readonly',
            },
        }

    def action_init_cron(self):
        """Initialize or update cron for this job"""
        self.ensure_one()
        
        IrCron = self.env['ir.cron']
        
        if self.cron_id:
            # Update existing cron
            self.cron_id.write({
                'name': f'Sync Inbound: {self.name}',
                'model_id': self.env.ref('ptg_data_sync.model_ptg_data_sync_job_inbound').id,
                'state': 'code',
                'code': f'model.browse({self.id}).action_run_now()',
                'interval_number': 1,
                'interval_type': 'hours',
                'numbercall': -1,
                'active': True,
            })
        else:
            # Create new cron
            cron = IrCron.create({
                'name': f'Sync Inbound: {self.name}',
                'model_id': self.env.ref('ptg_data_sync.model_ptg_data_sync_job_inbound').id,
                'state': 'code',
                'code': f'model.browse({self.id}).action_run_now()',
                'interval_number': 1,
                'interval_type': 'hours',
                'numbercall': -1,
                'active': True,
                'user_id': self.env.user.id,
            })
            self.cron_id = cron
        
        return True

    def _run_inbound(self):
        """
        Sync data from external engine (Firestore) to Odoo
        Uses item_ids to map fields and create/update Odoo records
        """
        self.ensure_one()
        
        try:
            self.write({
                'state': 'running',
                'last_error': False,
            })
            self.env.cr.commit()
            
            # Validate configuration
            if not self.target_model_id:
                raise ValidationError("Target Odoo Model is required")
            
            if not self.item_ids:
                raise ValidationError("Field mapping items are required for inbound sync")
            
            target_model = self.env[self.target_model_id.model]
            
            # Route to appropriate sync method based on engine type
            if self.engine_id.engine_type == 'firestore':
                synced_count = self._sync_from_firestore(target_model)
            elif self.engine_id.engine_type == 'mongodb':
                synced_count = self._sync_from_mongodb(target_model)
            elif self.engine_id.engine_type in ['sqlserver', 'mysql']:
                synced_count = self._sync_from_sql(target_model)
            else:
                raise ValidationError(f"Inbound sync not implemented for: {self.engine_id.engine_type}")
            
            # Update job status
            self.write({
                'state': 'done',
                'last_run': fields.Datetime.now(),
                'last_error': False,
            })
            
            _logger.info(f"[Inbound {self.name}] Successfully synced {synced_count} records")
            
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Sync Complete',
                    'message': f'Successfully synced {synced_count} records from {self.engine_id.name}',
                    'type': 'success',
                }
            }
            
        except Exception as e:
            error_msg = str(e)
            _logger.exception(f"[Inbound {self.name}] Sync failed: {error_msg}")
            
            self.write({
                'state': 'error',
                'last_run': fields.Datetime.now(),
                'last_error': error_msg,
            })
            
            # Post error message to chatter
            self.message_post(
                body=f"<p><strong>❌ Sync Failed</strong></p><p>Error: {error_msg}</p>",
                subject="Sync Error",
                message_type='notification',
                subtype_xmlid='mail.mt_note',
            )
            
            return {
                'type': 'ir.actions.client',
                'tag': 'display_notification',
                'params': {
                    'title': 'Sync Failed',
                    'message': error_msg,
                    'type': 'danger',
                    'sticky': True,
                }
            }
    
    def _sync_from_firestore(self, target_model):
        """Sync documents from Firestore to Odoo records"""
        self.ensure_one()
        
        # Validate conversion_id field exists in target model
        if 'conversion_id' not in target_model._fields:
            raise ValidationError(
                f"Target model '{self.target_model_id.model}' must have a 'conversion_id' field (Char) "
                f"to store the source document ID for inbound sync."
            )
        
        try:
            import firebase_admin
            from firebase_admin import credentials, firestore
        except ImportError:
            raise UserError("firebase-admin library is not installed. Please install it: pip install firebase-admin")
        
        if not self.engine_id.config_json:
            raise ValidationError("Firestore configuration JSON is required")
        
        try:
            # Parse config
            config_dict = json.loads(self.engine_id.config_json)
            
            # Create unique app name
            app_name = f"sync_inbound_{self.id}_{self.env.uid}"
            
            # Delete existing app if exists
            try:
                existing_app = firebase_admin.get_app(app_name)
                firebase_admin.delete_app(existing_app)
            except ValueError:
                pass
            
            # Initialize Firebase
            cred = credentials.Certificate(config_dict)
            app = firebase_admin.initialize_app(cred, name=app_name)
            db = firestore.client(app)
            
            # Get collection
            collection_name = self.source_collection
            collection_ref = db.collection(collection_name)
            
            # Apply filters from filter_domain
            query = self._build_firestore_query(collection_ref)
            
            # Fetch documents (with batch limit)
            docs = query.limit(self.batch_size).stream()
            
            synced_count = 0
            
            for doc in docs:
                try:
                    # Get document data
                    doc_data = doc.to_dict()
                    
                    # Build conversion_id from tags
                    source_data_with_id = {**doc_data, "id": doc.id}
                    conversion_id = self._build_conversion_key(source_data_with_id)
                    
                    # Prepare Odoo values from items
                    odoo_vals = self._prepare_inbound_data(doc_data)
                    
                    # Add conversion_id to values if configured
                    if conversion_id and 'conversion_id' in target_model._fields:
                        odoo_vals['conversion_id'] = conversion_id
                    
                    # Find existing record using conversion_id
                    existing = self._find_existing_record(target_model, doc_data, conversion_id)
                    
                    if existing.exists():
                        # Update existing record
                        existing.write(odoo_vals)
                        _logger.info(f"[Inbound] Updated record {existing.id} with conversion_id: {conversion_id or 'N/A'}")
                    else:
                        # Create new record
                        new_record = target_model.create(odoo_vals)
                        _logger.info(f"[Inbound] Created record {new_record.id} with conversion_id: {conversion_id or 'N/A'}")
                    
                    synced_count += 1
                    
                    if synced_count % 100 == 0:
                        _logger.info(f"[Firestore Inbound] Synced {synced_count} records")
                        self.env.cr.commit()
                
                except Exception as e:
                    _logger.error(f"Failed to sync document {doc.id}: {e}")
                    continue
            
            # Cleanup
            firebase_admin.delete_app(app)
            
            return synced_count
            
        except json.JSONDecodeError as e:
            raise ValidationError(f"Invalid Firestore configuration JSON: {e}")
        except Exception as e:
            # Cleanup on error
            try:
                firebase_admin.delete_app(firebase_admin.get_app(app_name))
            except:
                pass
            raise
    
    def _sync_from_mongodb(self, target_model):
        """Sync documents from MongoDB to Odoo records"""
        self.ensure_one()
        
        # Validate conversion_id field exists in target model
        if 'conversion_id' not in target_model._fields:
            raise ValidationError(
                f"Target model '{self.target_model_id.model}' must have a 'conversion_id' field (Char) "
                f"to store the source document ID for inbound sync."
            )
        
        try:
            from pymongo import MongoClient
        except ImportError:
            raise UserError("pymongo library is not installed. Please install it: pip install pymongo")
        
        if not self.engine_id.connection_string:
            raise ValidationError("MongoDB connection string is required")
        
        try:
            # Connect to MongoDB
            client = MongoClient(self.engine_id.connection_string)
            
            # Get database and collection
            # Extract database name from connection string or use default
            db_name = self.engine_id.connection_string.split('/')[-1].split('?')[0] or 'test'
            db = client[db_name]
            collection = db[self.source_collection]
            
            # Build query from filter_domain
            mongo_query = self._build_mongo_query()
            
            # Fetch documents with limit
            cursor = collection.find(mongo_query).limit(self.batch_size)
            
            synced_count = 0
            
            for doc in cursor:
                try:
                    # Build conversion_id from tags
                    conversion_id = self._build_conversion_key(doc)
                    
                    # Prepare Odoo values
                    odoo_vals = self._prepare_inbound_data(doc)
                    
                    # Add conversion_id to values if configured
                    if conversion_id and 'conversion_id' in target_model._fields:
                        odoo_vals['conversion_id'] = conversion_id
                    
                    # Find existing record using conversion_id
                    existing = self._find_existing_record(target_model, doc, conversion_id)
                    
                    if existing.exists():
                        existing.write(odoo_vals)
                        _logger.info(f"[MongoDB Inbound] Updated record {existing.id} with conversion_id: {conversion_id or 'N/A'}")
                    else:
                        new_record = target_model.create(odoo_vals)
                        _logger.info(f"[MongoDB Inbound] Created record {new_record.id} with conversion_id: {conversion_id or 'N/A'}")
                    
                    synced_count += 1
                    
                    if synced_count % 100 == 0:
                        _logger.info(f"[MongoDB Inbound] Synced {synced_count} records")
                        self.env.cr.commit()
                
                except Exception as e:
                    _logger.error(f"Failed to sync MongoDB document: {e}")
                    continue
            
            # Cleanup
            client.close()
            
            return synced_count
            
        except Exception as e:
            raise ValidationError(f"MongoDB sync error: {e}")
    
    def _sync_from_sql(self, target_model):
        """Sync rows from SQL Server/MySQL to Odoo records"""
        self.ensure_one()
        
        # Validate conversion_id field exists in target model
        if 'conversion_id' not in target_model._fields:
            raise ValidationError(
                f"Target model '{self.target_model_id.model}' must have a 'conversion_id' field (Char) "
                f"to store the source record ID for inbound sync."
            )
        
        try:
            import pyodbc
        except ImportError:
            raise UserError("pyodbc library is not installed. Please install it: pip install pyodbc")
        
        if not self.engine_id.connection_string:
            raise ValidationError("SQL connection string is required")
        
        try:
            # Connect to SQL database
            conn = pyodbc.connect(self.engine_id.connection_string)
            cursor = conn.cursor()
            
            # Build WHERE clause from filter_domain
            where_clause, params = self._build_sql_where()
            
            # Build SELECT query
            # Get field list from item_ids
            select_fields = [item.src_field for item in self.item_ids if item.src_field]
            select_clause = ', '.join(select_fields) if select_fields else '*'
            
            # Build full query with TOP/LIMIT based on database type
            if self.engine_id.engine_type == 'sqlserver':
                query = f"SELECT TOP {self.batch_size} {select_clause} FROM {self.source_collection} {where_clause}"
            else:  # MySQL
                query = f"SELECT {select_clause} FROM {self.source_collection} {where_clause} LIMIT {self.batch_size}"
            
            # Execute query
            if params:
                cursor.execute(query, params)
            else:
                cursor.execute(query)
            
            # Get column names
            columns = [column[0] for column in cursor.description]
            
            synced_count = 0
            
            for row in cursor:
                try:
                    # Convert row to dictionary
                    row_data = dict(zip(columns, row))
                    
                    # Build conversion_id from tags
                    conversion_id = self._build_conversion_key(row_data)
                    
                    # Prepare Odoo values
                    odoo_vals = self._prepare_inbound_data(row_data)
                    
                    # Add conversion_id to values if configured
                    if conversion_id and 'conversion_id' in target_model._fields:
                        odoo_vals['conversion_id'] = conversion_id
                    
                    # Find existing record using conversion_id
                    existing = self._find_existing_record(target_model, row_data, conversion_id)
                    
                    if existing.exists():
                        existing.write(odoo_vals)
                        _logger.info(f"[SQL Inbound] Updated record {existing.id} with conversion_id: {conversion_id or 'N/A'}")
                    else:
                        new_record = target_model.create(odoo_vals)
                        _logger.info(f"[SQL Inbound] Created record {new_record.id} with conversion_id: {conversion_id or 'N/A'}")
                    
                    synced_count += 1
                    
                    if synced_count % 100 == 0:
                        _logger.info(f"[SQL Inbound] Synced {synced_count} records")
                        self.env.cr.commit()
                
                except Exception as e:
                    _logger.error(f"Failed to sync SQL row: {e}")
                    continue
            
            # Cleanup
            cursor.close()
            conn.close()
            
            return synced_count
            
        except Exception as e:
            raise ValidationError(f"SQL sync error: {e}")
    
    def _prepare_inbound_data(self, doc_data):
        """
        Prepare Odoo values from Firestore document data using item_ids
        Handles field type conversion and Many2one lookups
        """
        self.ensure_one()
        
        vals = {}
        
        for item in self.item_ids.filtered(lambda i: i.status == 'active'):
            try:
                # Get raw value from document
                raw_value = item.get_value(direction='inbound', inbound_payload=doc_data)
                
                if raw_value is None:
                    continue
                
                # Convert based on field_type
                if item.field_type == 'many2one':
                    # Lookup related record
                    if item.related_model and item.related_field:
                        related_model = self.env[item.related_model]
                        domain = [(item.related_field, '=', raw_value)]
                        related_record = related_model.search(domain, limit=1)
                        vals[item.dest_field] = related_record.id if related_record else False
                    else:
                        # Direct ID
                        vals[item.dest_field] = int(raw_value) if raw_value else False
                
                elif item.field_type == 'integer':
                    vals[item.dest_field] = int(raw_value) if raw_value else 0
                
                elif item.field_type == 'float':
                    vals[item.dest_field] = float(raw_value) if raw_value else 0.0
                
                elif item.field_type == 'boolean':
                    vals[item.dest_field] = bool(raw_value)
                
                elif item.field_type in ['date', 'datetime']:
                    # Handle Firestore timestamp
                    if hasattr(raw_value, 'timestamp'):
                        from datetime import datetime
                        vals[item.dest_field] = datetime.fromtimestamp(raw_value.timestamp())
                    else:
                        vals[item.dest_field] = raw_value
                
                else:
                    # char, text, etc.
                    vals[item.dest_field] = str(raw_value) if raw_value else ''
            
            except Exception as e:
                _logger.warning(f"Failed to map inbound field {item.src_field}: {e}")
                continue
        
        return vals
    
    def _build_conversion_key(self, source_data):
        """
        Build conversion_id from source data using conversion_tag_ids
        Example: conversion_tags = ['_id', 'slug'] 
                 source_data = {'_id': '123', 'slug': 'test'}
                 → conversion_id = '123_test'
        """
        self.ensure_one()
        
        if not self.conversion_tag_ids:
            return False
        
        try:
            # Get values from source_data based on tag names
            key_parts = []
            for tag in self.conversion_tag_ids.sorted('name'):
                field_name = tag.name
                value = source_data.get(field_name)
                
                if value is not None:
                    # Convert to string and clean up
                    str_value = str(value).strip()
                    if str_value:
                        key_parts.append(str_value)
            
            if key_parts:
                conversion_id = '_'.join(key_parts)
                _logger.debug(f"Built conversion_id: {conversion_id} from tags: {[t.name for t in self.conversion_tag_ids]}")
                return conversion_id
            else:
                _logger.warning(f"Could not build conversion_id from tags: {[t.name for t in self.conversion_tag_ids]}")
                return False
                
        except Exception as e:
            _logger.error(f"Failed to build conversion_id: {e}")
            return False
    
    def _find_existing_record(self, target_model, source_data, conversion_id=None):
        """
        Find existing record in Odoo using conversion_id or id field
        
        Priority:
        1. Search by conversion_id if configured
        2. Fallback to id field from source_data
        """
        self.ensure_one()
        
        existing = self.env[target_model._name]
        
        # Try conversion_id first (if configured and target model has the field)
        print(conversion_id)
        if conversion_id and 'conversion_id' in target_model._fields:
            existing = target_model.search([('conversion_id', '=', conversion_id)], limit=1)
            print(existing)
            if existing:
                _logger.debug(f"Found existing record by conversion_id: {conversion_id} → ID: {existing.id}")
                return existing
        
        # Fallback to id field
        record_id = source_data.get('id')
        if record_id and str(record_id).isdigit():
            existing = target_model.browse(int(record_id))
            if existing.exists():
                _logger.debug(f"Found existing record by ID: {record_id}")
                return existing
        
        _logger.debug(f"No existing record found")
        return self.env[target_model._name]
    
    def _build_firestore_query(self, collection_ref):
        """
        Build Firestore query from filter_domain
        Example: [('state','=','new')] → collection_ref.where('state', '==', 'new')
        """
        if not self.filter_domain:
            return collection_ref
        
        try:
            domain = safe_eval(self.filter_domain)
            if not isinstance(domain, list):
                raise ValidationError("filter_domain must be a list of tuples")
            
            query = collection_ref
            for condition in domain:
                if not isinstance(condition, (tuple, list)) or len(condition) != 3:
                    _logger.warning(f"Invalid domain condition: {condition}")
                    continue
                
                field, operator, value = condition
                
                # Map Odoo operators to Firestore operators
                firestore_op_map = {
                    '=': '==',
                    '!=': '!=',
                    '<': '<',
                    '<=': '<=',
                    '>': '>',
                    '>=': '>=',
                    'in': 'in',
                    'not in': 'not-in',
                }
                
                firestore_op = firestore_op_map.get(operator)
                if not firestore_op:
                    _logger.warning(f"Unsupported Firestore operator: {operator}")
                    continue
                
                # Use filter() instead of where() to avoid deprecation warning
                try:
                    from google.cloud.firestore_v1.base_query import FieldFilter
                    query = query.where(filter=FieldFilter(field, firestore_op, value))
                except ImportError:
                    # Fallback to old syntax if FieldFilter is not available
                    query = query.where(field, firestore_op, value)
            
            return query
            
        except Exception as e:
            _logger.error(f"Failed to build Firestore query: {e}")
            return collection_ref
    
    def _build_mongo_query(self):
        """
        Build MongoDB query from filter_domain
        Example: [('state','=','new')] → {'state': 'new'}
        """
        if not self.filter_domain:
            return {}
        
        try:
            domain = safe_eval(self.filter_domain)
            if not isinstance(domain, list):
                raise ValidationError("filter_domain must be a list of tuples")
            
            mongo_query = {}
            for condition in domain:
                if not isinstance(condition, (tuple, list)) or len(condition) != 3:
                    _logger.warning(f"Invalid domain condition: {condition}")
                    continue
                
                field, operator, value = condition
                
                # Map Odoo operators to MongoDB operators
                if operator == '=':
                    mongo_query[field] = value
                elif operator == '!=':
                    mongo_query[field] = {'$ne': value}
                elif operator == '<':
                    mongo_query[field] = {'$lt': value}
                elif operator == '<=':
                    mongo_query[field] = {'$lte': value}
                elif operator == '>':
                    mongo_query[field] = {'$gt': value}
                elif operator == '>=':
                    mongo_query[field] = {'$gte': value}
                elif operator == 'in':
                    mongo_query[field] = {'$in': value if isinstance(value, list) else [value]}
                elif operator == 'not in':
                    mongo_query[field] = {'$nin': value if isinstance(value, list) else [value]}
                elif operator == 'like' or operator == 'ilike':
                    # MongoDB regex for LIKE
                    mongo_query[field] = {'$regex': value.replace('%', '.*'), '$options': 'i' if operator == 'ilike' else ''}
                else:
                    _logger.warning(f"Unsupported MongoDB operator: {operator}")
            
            return mongo_query
            
        except Exception as e:
            _logger.error(f"Failed to build MongoDB query: {e}")
            return {}
    
    def _build_sql_where(self):
        """
        Build SQL WHERE clause from filter_domain
        Example: [('state','=','new')] → "WHERE state = 'new'"
        Returns tuple: (where_clause, params) for parameterized queries
        """
        if not self.filter_domain:
            return "", []
        
        try:
            domain = safe_eval(self.filter_domain)
            if not isinstance(domain, list):
                raise ValidationError("filter_domain must be a list of tuples")
            
            conditions = []
            params = []
            
            for condition in domain:
                if not isinstance(condition, (tuple, list)) or len(condition) != 3:
                    _logger.warning(f"Invalid domain condition: {condition}")
                    continue
                
                field, operator, value = condition
                
                # Build SQL condition
                if operator == '=':
                    conditions.append(f"{field} = ?")
                    params.append(value)
                elif operator == '!=':
                    conditions.append(f"{field} != ?")
                    params.append(value)
                elif operator == '<':
                    conditions.append(f"{field} < ?")
                    params.append(value)
                elif operator == '<=':
                    conditions.append(f"{field} <= ?")
                    params.append(value)
                elif operator == '>':
                    conditions.append(f"{field} > ?")
                    params.append(value)
                elif operator == '>=':
                    conditions.append(f"{field} >= ?")
                    params.append(value)
                elif operator == 'in':
                    if isinstance(value, list):
                        placeholders = ','.join(['?'] * len(value))
                        conditions.append(f"{field} IN ({placeholders})")
                        params.extend(value)
                    else:
                        conditions.append(f"{field} = ?")
                        params.append(value)
                elif operator == 'not in':
                    if isinstance(value, list):
                        placeholders = ','.join(['?'] * len(value))
                        conditions.append(f"{field} NOT IN ({placeholders})")
                        params.extend(value)
                    else:
                        conditions.append(f"{field} != ?")
                        params.append(value)
                elif operator in ['like', 'ilike']:
                    # SQL Server uses LIKE, case insensitive by default
                    # MySQL uses LIKE (case insensitive) or LIKE BINARY (case sensitive)
                    conditions.append(f"{field} LIKE ?")
                    params.append(value)
                else:
                    _logger.warning(f"Unsupported SQL operator: {operator}")
            
            if conditions:
                where_clause = "WHERE " + " AND ".join(conditions)
                return where_clause, params
            else:
                return "", []
            
        except Exception as e:
            _logger.error(f"Failed to build SQL WHERE clause: {e}")
            return "", []
