"""Modular Flask Blueprints for the eNSP Classic / Pro unified workbench.

Blueprints receive the live service module (`svc`) at registration time so they
never `import app` directly (preventing `__main__` double-execution under
`python app.py` and preserving full monkeypatch compatibility in tests).
"""
from routes.datacenter_routes import create_datacenter_blueprint
from routes.device_routes import create_device_blueprint
from routes.pro_routes import create_pro_blueprint
from routes.topology_routes import create_topology_blueprint


def register_blueprints(flask_app, svc):
    flask_app.register_blueprint(create_pro_blueprint(svc))
    flask_app.register_blueprint(create_device_blueprint(svc))
    flask_app.register_blueprint(create_topology_blueprint(svc))
    flask_app.register_blueprint(create_datacenter_blueprint(svc))
