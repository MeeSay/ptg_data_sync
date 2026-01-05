{
    "name": "ptg_data_sync",
    "version": "16.0.2.0.0",
    "summary": "Data sync hub: engines registry and runtime chooser",
    "category": "Tools",
    "author": "BiTech",
    "license": "LGPL-3",
    "depends": ["base", "mail"],
    "external_dependencies": {
        "python": ["pyodbc", "pymongo", "firebase_admin"],
    },
    "data": [
        "security/ir.model.access.csv",
        "views/db_engine_views.xml",
        "views/job_outbound_views.xml",
        "views/job_inbound_views.xml",
        "views/menu.xml",
    ],
    "installable": True,
}