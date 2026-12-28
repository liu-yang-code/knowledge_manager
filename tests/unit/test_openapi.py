from knowledge_manager.main import create_app
from fastapi.testclient import TestClient

def test_openapi_schema():
    app = create_app()
    # Mocking necessary infra
    # Just checking if it loads without crashing for now
    try:
        app.openapi()
    except Exception as e:
        pytest.fail(f"OpenAPI generation failed: {e}")
