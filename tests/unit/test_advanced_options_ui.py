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
import shutil
import subprocess

from bs4 import BeautifulSoup
from langgraph_system_generator.utils.model_compatibility import RETIRED_OPENAI_MODELS


def test_model_controls_execute_with_server_profiles_and_stale_history():
    node = shutil.which("node")
    if not node:
        import pytest
        pytest.skip("Node required for browser control harness")
    source = Path(__file__).parents[2] / "src/langgraph_system_generator/api/static/app.js"
    script = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const source = fs.readFileSync(process.argv[1], 'utf8');
class Element {
  constructor() { this.children = []; this.value = ''; this.style = {}; this.disabled = false; }
  replaceChildren() { this.children = []; }
  appendChild(item) { this.children.push(item); }
  dispatchEvent() { context.refreshModelControls(); }
  scrollIntoView() {}
  remove() {}
}
const ids = {};
for (const id of ['openaiModelOptions','prompt','mode','outputDir','temperature','tempValue','maxTokens','agentType','historyCard']) ids[id] = new Element();
const modelSelect = new Element(), customModelInput = new Element(), customEndpointInput = new Element();
const reasoningSelect = new Element(), reasoningHelp = new Element(), capabilitiesStatus = new Element();
Object.defineProperty(modelSelect, 'options', {get: () => [{value:''}, ...ids.openaiModelOptions.children, {value:'custom'}]});
const profiles = [
  {id:'gpt-6-luna', label:'Luna', reasoning_efforts:['none','low','medium','high','xhigh','max'], default_reasoning_effort:'low', max_output_tokens:128000},
  {id:'gpt-6.2-sol', label:'Sol', reasoning_efforts:['low','medium','high','xhigh','max'], default_reasoning_effort:null, max_output_tokens:128000}
];
const context = {
  document: {createElement: () => new Element(), getElementById: id => ids[id], querySelectorAll: () => [], body: new Element()},
  modelSelect, customModelInput, customEndpointInput, reasoningSelect, reasoningHelp, capabilitiesStatus,
  maxTokensInput: ids.maxTokens, temperatureSlider: ids.temperature, modelCapabilities:null,
  modelCapabilitiesLoading:true, pendingHistoryReasoning:null,
  form: new Element(), Event: class {}, setTimeout() {},
  fetch: async () => ({ok:true, json:async () => ({default_model:'gpt-6-luna', models:profiles})}),
};
vm.createContext(context);
vm.runInContext(source.slice(source.indexOf('function selectedModelProfile()'), source.indexOf('// Theme toggle')), context);
vm.runInContext(source.slice(source.indexOf('function rerunFromHistory('), source.indexOf('// History toggle button')), context);
(async () => {
  context.rerunFromHistory({fullData:{prompt:'test',model:'gpt-6.2-sol',reasoning_effort:'xhigh'}});
  assert.equal(context.pendingHistoryReasoning, 'xhigh');
  await context.loadModelCapabilities();
  assert.equal(reasoningSelect.value, 'xhigh');
  modelSelect.value = '';
  context.refreshModelControls('');
  assert.equal(ids.openaiModelOptions.children.length, 2);
  assert.equal(reasoningSelect.children[0].textContent, 'Notebook Foundry default (Low)');
  assert.equal(ids.maxTokens.max, '128000');
  assert.equal(ids.temperature.disabled, true);
  assert.equal(reasoningSelect.children.find(x => x.value === 'xhigh').textContent, 'Extra high');
  reasoningSelect.value = 'none';
  modelSelect.value = 'gpt-6.2-sol';
  context.refreshModelControls();
  assert.equal(reasoningSelect.value, '');
  assert(reasoningHelp.textContent.includes('was cleared'));
  assert.equal(reasoningSelect.children[0].textContent, 'Provider default');
  context.rerunFromHistory({fullData:{prompt:'test',model:'gpt-6.2-sol',reasoning_effort:'none',max_tokens:4000}});
  assert.equal(reasoningSelect.value, '');
  assert(reasoningHelp.textContent.includes('was cleared'));
  context.rerunFromHistory({fullData:{prompt:'test',model:'gpt-6.2-sol',reasoning_effort:'xhigh'}});
  assert.equal(reasoningSelect.value, 'xhigh');
  assert.equal(ids.maxTokens.value, '');
  context.rerunFromHistory({fullData:{prompt:'test',model:'retired-or-unlisted',reasoning_effort:'high'}});
  assert.equal(modelSelect.value, 'custom');
  assert.equal(customModelInput.value, 'retired-or-unlisted');
  assert.equal(reasoningSelect.value, '');
  assert(reasoningHelp.textContent.includes('was cleared'));
  context.fetch = async () => {throw Error('offline')};
  await context.loadModelCapabilities();
  assert(capabilitiesStatus.textContent.includes('Server default and exact model identifiers remain available'));
  assert.equal(reasoningSelect.disabled, true);
  console.log('model controls and stale history verified');
})().catch(error => {console.error(error); process.exitCode=1});
"""
    result = subprocess.run([node, "-e", script, str(source)], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "verified" in result.stdout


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
    assert soup.find(id="openaiModelOptions") is not None
    assert soup.find(id="reasoningEffort").has_attr("disabled")
    assert "Provider default" in soup.find(id="maxTokens").get("placeholder")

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
