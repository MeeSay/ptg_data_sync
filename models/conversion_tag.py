from odoo import api, fields, models, _

class PtgDataSyncConversionTag(models.Model):
    _name = "ptg_data_sync.conversion_tag"
    _description = "Conversion Tag for Data Sync"

    name = fields.Char(string="Tag Name", required=True)
    description = fields.Text(string="Description")