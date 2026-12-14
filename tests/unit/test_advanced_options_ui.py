"""
Static file validation for Advanced Options toggle structure and behavior.

This module verifies that the HTML, JavaScript, and CSS for the Advanced
Options panel are defined correctly, and that all required static files exist.

Note: These tests validate the static file structure but do not test runtime
behavior. For true end-to-end testing of the toggle functionality, consider
using browser automation tools like Selenium or Playwright to verify that
clicking the button actually changes panel visibility at runtime.
"""

from pathlib import Path

from bs4 import BeautifulSoup
from langgraph_system_generator.utils.model_compatibility import RETIRED_OPENAI_MODELS


def test_advanced_options_html_structure():
    """Verify HTML structure is correct for Advanced Options toggle."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    html_file = repo_root / "src/langgraph_system_generator/api/static/index.html"
    content = html_file.read_text(encoding="utf-8")
    soup = BeautifulSoup(content, "html.parser")
    
    # Check button exists with correct attributes
    button = soup.find(id="advancedToggle")
    assert button is not None, "Missing advancedToggle button"
    assert button.get("aria-expanded") == "false", \
        "Button should start with aria-expanded=false"
    assert button.get("aria-controls") == "advancedPanel", \
        "Button should have aria-controls set to advancedPanel"
    
    # Check panel exists with correct initial state
    panel = soup.find(id="advancedPanel")
    assert panel is not None, "Missing advancedPanel element"
    style_attr = panel.get("style") or ""
    assert "display:none" in style_attr.replace(" ", "") or "display: none" in style_attr, \
        "Panel should start hidden with display: none"
    
    # Check all advanced form fields exist
    required_fields = [
        "model", "customModel", "customEndpoint", "preset", "temperature", "maxTokens",
        "agentType", "memoryConfig", "graphStyle", "retrieverType", "documentLoader"
    ]
    for field_id in required_fields:
        field = soup.find(id=field_id)
        assert field is not None, f"Missing required field with id={field_id}"
    
    # Check custom endpoint group starts hidden
    custom_group = soup.find(id="customEndpointGroup")
    assert custom_group is not None, "Missing customEndpointGroup"
    style_attr = custom_group.get("style") or ""
    assert "display:none" in style_attr.replace(" ", "") or "display: none" in style_attr, \
        "Custom endpoint group should start hidden"
    
    # Check model select has optgroups for organization
    model_select = soup.find(id="model")
    optgroups = model_select.find_all("optgroup")
    assert len(optgroups) > 0, "Model select should have optgroups for organization"
    
    # Verify supported optgroups exist
    optgroup_labels = [og.get("label") for og in optgroups]
    assert "OpenAI" in optgroup_labels, "Missing OpenAI optgroup"
    assert "Custom" in optgroup_labels, "Missing Custom optgroup"

    model_options = {
        option.get("value"): option.get_text(" ", strip=True)
        for option in model_select.find_all("option")
    }
    assert model_options[""] == "Server default"
    assert RETIRED_OPENAI_MODELS.isdisjoint(model_options)
    expected_openai_models = {
        "gpt-6-luna": "GPT-6 Luna (Low reasoning)",
        "gpt-5.5": "GPT-5.5 (Latest flagship)",
        "gpt-5.4": "GPT-5.4 (Current balanced)",
        "gpt-5.4-mini": "GPT-5.4 Mini (Current cost-effective)",
        "gpt-5.4-nano": "GPT-5.4 Nano (Current fastest)",
        "gpt-5.2": "GPT-5.2 (Previous flagship)",
    }
    for value, label in expected_openai_models.items():
        assert model_options.get(value) == label, f"Missing current model option: {value}"

    max_tokens_input = soup.find(id="maxTokens")
    assert max_tokens_input is not None, "Missing maxTokens input"
    assert max_tokens_input.get("step") == "1", (
        "Max token input should accept any integer token budget supported by the API"
    )

    unsupported_field_ids = ["preset", "memoryConfig", "graphStyle", "retrieverType", "documentLoader"]
    for field_id in unsupported_field_ids:
        field = soup.find(id=field_id)
        assert field is not None, f"Missing unsupported field with id={field_id}"
        assert field.has_attr("disabled"), f"{field_id} should be disabled until supported"

    unsupported_help_texts = [
        "Roadmap placeholder only. Not part of the current live-generation contract.",
        "Roadmap placeholder only. Not part of the current live-generation contract.",
        "Roadmap placeholder only. Not part of the current live-generation contract.",
        "Roadmap placeholder only. Not part of the current live-generation contract.",
        "Roadmap placeholder only. Not part of the current live-generation contract.",
    ]
    page_text = soup.get_text(" ", strip=True)
    for help_text in unsupported_help_texts:
        assert help_text in page_text, (
            "Unsupported controls should clearly say they are roadmap placeholders "
            "and not part of the current contract"
        )
    
    # Check JavaScript is loaded
    scripts = soup.find_all("script")
    has_app_script = any(
        tag.get("src") == "/static/app.js" for tag in scripts
    )
    assert has_app_script, "Missing app.js script tag"


def test_advanced_options_javascript():
    """Verify JavaScript toggle logic is correct.
    
    Note: This test uses string matching to validate JavaScript structure.
    For more robust validation, consider using a JavaScript parser like
    esprima to validate the AST structure.
    """
    repo_root = Path(__file__).resolve().parent.parent.parent
    js_file = repo_root / "src/langgraph_system_generator/api/static/app.js"
    content = js_file.read_text(encoding="utf-8")
    
    # Check event listener exists
    assert "advancedToggle.addEventListener('click'" in content, \
        "Missing click event listener for advancedToggle"
    
    # Check toggle logic
    assert "getAttribute('aria-expanded')" in content, \
        "Missing check for aria-expanded attribute"
    assert "advancedPanel.style.display = 'block'" in content, \
        "Missing logic to show panel"
    assert "advancedPanel.style.display = 'none'" in content, \
        "Missing logic to hide panel"
    assert "setAttribute('aria-expanded', 'true')" in content, \
        "Missing logic to set aria-expanded to true"
    assert "setAttribute('aria-expanded', 'false')" in content, \
        "Missing logic to set aria-expanded to false"
    
    # Check model change event listener for custom endpoint
    assert "modelSelect.addEventListener('change'" in content, \
        "Missing change event listener for model select"
    assert "customEndpointGroup.style.display" in content, \
        "Missing logic to show/hide custom endpoint group"
    assert "customModelInput.required = showModelOverride" in content, \
        "Missing logic to require a custom model identifier"
    assert "const savedModel = data.model || '';" in content
    assert "const useModelOverride = Boolean(data.custom_endpoint) || !listedModel;" in content
    assert "customModelInput.value = useModelOverride ? savedModel : '';" in content
    assert "else if (model) {" in content, "Server defaults should omit the model field"

    unsupported_serialization_patterns = [
        "formData.get('preset')",
        "formData.get('memoryConfig')",
        "formData.get('graphStyle')",
        "formData.get('retrieverType')",
        "formData.get('documentLoader')",
        "data.preset",
        "data.memory_config",
        "data.graph_style",
        "data.retriever_type",
        "data.document_loader",
    ]
    for pattern in unsupported_serialization_patterns:
        assert pattern not in content, (
            f"Unsupported option should not be serialized into requests: {pattern}"
        )


def test_advanced_options_css():
    """Verify CSS styling for toggle icon and panel animation."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    css_file = repo_root / "src/langgraph_system_generator/api/static/style.css"
    content = css_file.read_text(encoding="utf-8")
    
    # Check toggle icon rotation
    assert ".toggle-icon" in content, "Missing .toggle-icon class"
    assert '.advanced-toggle[aria-expanded="true"] .toggle-icon' in content, \
        "Missing CSS rule for icon rotation when expanded"
    assert "transform: rotate(90deg)" in content, \
        "Missing rotate transform for icon"
    
    # Check panel animation
    assert ".advanced-panel" in content, "Missing .advanced-panel class"
    assert "animation: slideDown" in content, \
        "Missing slideDown animation for panel"
    assert "@keyframes slideDown" in content, \
        "Missing slideDown keyframes definition"


def test_static_files_exist():
    """Verify all static files exist in the correct location."""
    repo_root = Path(__file__).resolve().parent.parent.parent
    static_dir = repo_root / "src/langgraph_system_generator/api/static"
    
    assert static_dir.exists(), f"Static directory not found: {static_dir}"
    assert (static_dir / "index.html").exists(), "index.html not found"
    assert (static_dir / "app.js").exists(), "app.js not found"
    assert (static_dir / "style.css").exists(), "style.css not found"
