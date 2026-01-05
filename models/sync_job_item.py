from odoo import api, fields, models
from odoo.exceptions import ValidationError
from odoo.tools.safe_eval import safe_eval

class ConsDataSyncJobItem(models.Model):
    _name = "ptg_data_sync.job_item"
    _description = "Job Field Item"
    _order = "z_order, id"

    name = fields.Char(compute="_compute_name", store=False)
    outbound_id = fields.Many2one("ptg_data_sync.job_outbound", ondelete="cascade")
    inbound_id = fields.Many2one("ptg_data_sync.job_inbound", ondelete="cascade")

    src_field = fields.Char(required=True, string="Source Field")
    dest_field = fields.Char(required=True, string="Destination Field")

    # Inbound-specific: field type for Odoo model generation
    field_type = fields.Selection([
        ('char', 'Char'),
        ('integer', 'Integer'),
        ('float', 'Float'),
        ('boolean', 'Boolean'),
        ('date', 'Date'),
        ('datetime', 'Datetime'),
        ('text', 'Text'),
        ('many2one', 'Many2one'),
    ], string="Field Type", help="Used for inbound sync and model generation")
    
    # Many2one configuration
    related_model = fields.Char(string="Related Model", help="Model name for Many2one (e.g., res.partner)")
    related_field = fields.Char(string="Related Field", help="Field to search on related model (e.g., email, id)")

    # Chạy trước khi sync; context có biến 'value'
    preprocess_code = fields.Text(string="Preprocess Code")

    status = fields.Selection([
        ("active", "Active"),
        ("skip", "Skip"),
        ("disabled", "Disabled"),
    ], default="active")

    # Sử dụng widget="handle" trên tree view
    z_order = fields.Integer(string="Order", default=10)

    @api.depends("src_field", "dest_field")
    def _compute_name(self):
        for rec in self:
            rec.name = f"{rec.src_field} → {rec.dest_field}" if rec.src_field and rec.dest_field else "Mapping"

    @api.constrains("outbound_id", "inbound_id")
    def _check_link_exclusive(self):
        for rec in self:
            if bool(rec.outbound_id) == bool(rec.inbound_id):
                raise ValidationError("Job Item must belong to exactly one job (Outbound or Inbound)")

    # ---- Runtime helpers ----
    def run_preprocess(self, value):
        """Execute preprocess_code safely with local 'value'."""
        self.ensure_one()
        code = (self.preprocess_code or "").strip()
        if not code:
            return value
        safe_locals = {"value": value}
        safe_globals = {
            "len": len, "min": min, "max": max,
            "str": str, "int": int, "float": float, "bool": bool,
        }
        # The code may modify 'value' in place; we read it back afterwards
        safe_eval(code, safe_globals, safe_locals, mode="exec", nocopy=True)
        return safe_locals.get("value", value)

    def get_value(self, *, direction, odoo_record=None, inbound_payload=None):
        """
        Lấy giá trị thô theo hướng:
        - direction='outbound': đọc từ odoo_record theo src_field (hỗ trợ path a.b.c)
        - direction='inbound' : đọc từ inbound_payload (dict) theo src_field (hỗ trợ path a.b.c)
        Sau đó áp dụng preprocess_code và trả về giá trị cuối.
        """
        self.ensure_one()
        if direction not in ("outbound", "inbound"):
            raise ValidationError("direction must be 'inbound' or 'outbound'")

        if direction == "outbound":
            if odoo_record is None:
                raise ValidationError("odoo_record is required for outbound value fetch")
            raw = self._resolve_attr_path(odoo_record, self.src_field)
        else:
            payload = inbound_payload or {}
            raw = self._resolve_dict_path(payload, self.src_field)

        return self.run_preprocess(raw)

    # ---- path resolvers ----
    def _resolve_attr_path(self, record, path):
        value = record
        for part in (path or "").split("."):
            if not part:
                continue
            if hasattr(value, part):
                value = getattr(value, part)
                # if it's a recordset, use id for m2o
                try:
                    value = value.id if hasattr(value, "id") and getattr(value, "_name", False) else value
                except Exception:
                    pass
            else:
                return None
        return value

    def _resolve_dict_path(self, data, path):
        value = data
        for part in (path or "").split("."):
            if not part:
                continue
            if isinstance(value, dict) and part in value:
                value = value.get(part)
            else:
                return None
        return value
