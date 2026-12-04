"""Unified Home and room HEM settings, exact-device writes, and Options lifecycle.

Runs against the production card in Chromium with mocked HA transports.
No Home Assistant configuration or actual hardware is modified.
"""
from __future__ import annotations
from pathlib import Path
import runpy
import os
import shutil

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[2]
CARD = ROOT / "custom_components/environment_manager/frontend/home-environment-manager-card.js"
room = runpy.run_path(str(ROOT / ".github/tests/test_beta114_room_settings.py"))
base = runpy.run_path(str(ROOT / ".github/tests/test_beta108_setpoint_feedback_browser.py"))
chrome = os.getenv("CHROME_BIN") or shutil.which("chromium") or shutil.which("google-chrome")
assert chrome, "Chromium is required for HEM settings verification"

with sync_playwright() as pw:
    browser = pw.chromium.launch(executable_path=chrome, headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage"])
    page = browser.new_page(viewport={"width": 390, "height": 950})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_content("""<!doctype html><html><head><style>
        body{margin:0;font:14px Arial;color:#eee;background:#111;
        --card-background-color:#202830;--secondary-background-color:#293440;
        --divider-color:#475665;--primary-color:#03a9f4;
        --primary-text-color:#eef2f6;--secondary-text-color:#b4bfca}
        </style></head><body></body></html>""")
    page.evaluate(base["icon_fixture"]())
    page.add_script_tag(path=str(CARD))
    states = base["fixture_definitions"]()["states"]
    rooms = states["sensor.hem"]["attributes"]["dashboard"]["rooms"]
    states["sensor.hem"]["attributes"]["dashboard"]["rooms"] = rooms[:2]
    page.evaluate(room["SETUP"], {"states": states, "form": room["FORM"], "native": False})
    page.evaluate(r"""() => {
        card._homeDeviceId="home-device";
        card._hass.entities["sensor.hem"].device_id="home-device";
        card._hass.connection={};
        card._hass.states["number.home_timeout"]={
          state:"35",attributes:{friendly_name:"Home arrival timeout",min:1,max:120,step:1}
        };
        card._hass.states["select.home_language"]={
          state:"auto",attributes:{friendly_name:"Home announcement language",
            options:["auto","el","de","fr","es","it","nl"]}
        };
        card._hass.states["number.bedroom_timeout"]={
          state:"15",attributes:{friendly_name:"Foreign room timeout",min:1,max:120,step:1}
        };
        card._hass.states["switch.foreign_entry"]={
          state:"on",attributes:{friendly_name:"Foreign entry"}
        };
        window.homeRegistry=[
          {entity_id:"number.home_timeout",device_id:"home-device",config_entry_id:"entry0",
           platform:"environment_manager",unique_id:"entry0_arrival_preparation_timeout"},
          {entity_id:"select.home_language",device_id:"home-device",config_entry_id:"entry0",
           platform:"environment_manager",unique_id:"entry0_home_language"},
          {entity_id:"number.bedroom_timeout",device_id:"bed-device",config_entry_id:"entry0",
           platform:"environment_manager",unique_id:"entry0_area_room1_timeout"},
          {entity_id:"switch.foreign_entry",device_id:"home-device",config_entry_id:"other",
           platform:"environment_manager",unique_id:"other_home_switch"}
        ];
        window.homeForm={
          type:"form",step_id:"setup_general",flow_id:"optionsHOME",handler:"entry0",
          errors:{},data_schema:[
            {name:"weather_entities",default:["weather.home"],selector:{
              select:{multiple:true,options:[
                {value:"weather.home",label:"Weather home"},
                {value:"weather.second",label:"Weather second"}]}}},
            {name:"general_home_policy",default:"any_home",selector:{
              select:{multiple:false,options:[
                {value:"any_home",label:"Any home"},{value:"all_home",label:"All home"}]}}},
            {name:"general_away_cooldown_minutes",default:10,selector:{
              number:{min:0,max:240,step:1,unit_of_measurement:"min"}}},
            ...["on","off"].map(state=>({
              name:"general_away_when_"+state,default:[],selector:{select:{multiple:true,
                options:[
                  {value:"input_boolean.vacation",label:"Διακοπές"},
                  {value:"binary_sensor.gate",label:"Garden gate"},
                  ...(state==="off"?Array.from({length:25},(_,i)=>"switch.spare_"+(i+1)):[])
                ]}}
            })),
            {name:"pollen_avoid_ventilation",default:false,selector:{boolean:{}}},
            {name:"tts_engine",default:"tts.piper",selector:{
              select:{options:["tts.piper","tts.other","tts.third","tts.fourth",
                "tts.fifth","tts.sixth","tts.seventh"]}}}
          ]
        };
        window.homeCalls=[];
        window.nativeCalls=[];
        card._hass.callService=(...args)=>{nativeCalls.push(args);return Promise.resolve();};
        card._hass.callWS=async request=>{
          if(request.type==="config/entity_registry/list")return homeRegistry;
          throw Error("Unexpected websocket operation");
        };
        card._hass.callApi=async (method,path,data)=>{
          homeCalls.push({method,path,data});
          if(method==="DELETE")return {};
          if(path==="config/config_entries/options/flow")return {
            type:"menu",handler:"entry0",flow_id:"optionsHOME",
            menu_options:["choose_rooms","edit_room_room0","general_settings"]
          };
          if(data?.next_step_id==="general_settings")return homeForm;
          if(method==="POST" && data?.weather_entities){
            for(const field of homeForm.data_schema)field.default=structuredClone(data[field.name]);
            return {type:"create_entry",flow_id:"optionsHOME"};
          }
          throw Error("Unknown options call "+path);
        };
        card._renderContent(true);
    }""")
    # Verify the card's Home gear opens the complete settings dialog.
    assert page.evaluate("Boolean(card.shadowRoot.querySelector('[data-edit-home]:not([disabled])'))")
    page.evaluate("card.shadowRoot.querySelector('[data-edit-home]').click()")
    page.wait_for_function("card._homeSettingsDialog128?.fullRegistry127?.length===4")
    dialog = page.locator("dialog.hem-home-options128")
    expect(dialog).to_be_visible()
    assert page.evaluate("homeCalls.some(c=>c.data?.next_step_id==='general_settings')")
    assert dialog.locator("[data-hem-home-field128]").count() == 7
    assert dialog.locator('[data-hem-home-category128="presence"]').count() == 1
    assert dialog.locator('[data-hem-home-category128="weather"]').count() == 1
    assert dialog.locator('[data-hem-home-category128="alerts"]').count() == 1
    assert dialog.locator('[data-hem-full-row127="number.home_timeout"]').count() == 1
    assert dialog.locator('[data-hem-full-row127="select.home_language"]').count() == 1
    assert dialog.locator('[data-hem-full-row127="number.bedroom_timeout"]').count() == 0
    assert dialog.locator('[data-hem-full-row127="switch.foreign_entry"]').count() == 0
    # All draft/native settings share one top-level category each.
    assert dialog.locator('[data-hem-home-form-groups128] > details').count() == 4
    assert dialog.locator('[data-hem-home-category128="other"]').count() == 0
    assert dialog.locator('[data-hem-full-category127="other"]').count() == 0
    assert dialog.locator('[data-hem-home-category128="presence"] [data-hem-home-field128="general_home_policy"]').count()==1
    assert dialog.locator('[data-hem-home-category128="presence"] [data-hem-full-row127="number.home_timeout"]').count()==1
    assert dialog.locator('[data-hem-home-category128="alerts"] [data-hem-full-row127="select.home_language"]').count()==1

    dialog.locator('[data-hem-home-category128="weather"] > summary').click()
    expect(dialog.locator('[data-hem-home-field128="weather_entities"] input[type="search"]')).to_have_count(0)
    dialog.locator('[data-hem-home-input128="weather_entities"][value="weather.second"]').check()
    dialog.locator('[data-hem-home-category128="presence"] > summary').click()
    dialog.locator('[data-hem-home-input128="general_home_policy"]').select_option("all_home")
    dialog.locator('[data-hem-home-input128="general_away_cooldown_minutes"]').fill("23")
    for state in ("on", "off"):
        away = dialog.locator(
            f'[data-hem-home-category128="presence"] [data-hem-home-field128="general_away_when_{state}"]'
        )
        expect(away).to_be_visible()
        search = away.get_by_role("searchbox")
        expect(search).to_be_visible()
        choices = away.locator('input[type="checkbox"]')
        expect(choices).to_have_count(2 if state == "on" else 27)
        search.fill("ΔΙΑΚΟΠΕΣ")
        expect(choices.filter(visible=True)).to_have_count(1)
        away.locator('input[value="input_boolean.vacation"]').check()
        second_choice = "binary_sensor.gate" if state == "on" else "switch.spare_3"
        search.fill(second_choice.upper())
        expect(choices.filter(visible=True)).to_have_count(1)
        assert away.locator('input[value="input_boolean.vacation"]').is_checked()
        away.locator(f'input[value="{second_choice}"]').check()
        search.fill("unmatched phrase")
        expect(choices.filter(visible=True)).to_have_count(0)
        expect(away.get_by_text("No matching entities")).to_be_visible()
        search.fill("")
        expect(away.locator('input:checked')).to_have_count(2)
    # Toggle a far-down option with the keyboard while both scroll containers
    # are partway down. The selection moves, not the viewport or focus.
    long_picker = dialog.locator('[data-hem-home-field128="general_away_when_off"]')
    listbox = long_picker.get_by_role("group")
    candidate = long_picker.locator('[value="switch.spare_17"]')
    candidate.scroll_into_view_if_needed()
    candidate.evaluate("el => el.focus({preventScroll:true})")
    scroll_state = """list => [list.scrollTop,
        list.closest('.hem-room-options-body114').scrollTop, window.scrollY]"""
    before = listbox.evaluate(scroll_state)
    assert before[0] > 0 and before[1] > 0, before
    original = listbox.locator('input').evaluate_all("rows => rows.map(row => row.value)")
    assert original[:2] == ["input_boolean.vacation", "switch.spare_3"], original
    page.keyboard.press("Space")
    grouped = listbox.locator('input').evaluate_all("rows => rows.map(row => row.value)")
    assert grouped[:3] == ["input_boolean.vacation", "switch.spare_3", "switch.spare_17"], grouped
    page.evaluate("new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
    assert listbox.evaluate(scroll_state) == before
    expect(candidate).to_be_focused()
    # Browsers without Element.moveBefore use the focus-preserving fallback.
    listbox.evaluate("el => el.moveBefore = undefined")
    page.keyboard.press("Space")
    assert listbox.locator('input').evaluate_all("rows => rows.map(row => row.value)") == original
    assert listbox.evaluate(scroll_state) == before
    expect(candidate).to_be_focused()
    dialog.locator('[data-hem-home-category128="alerts"] > summary').click()
    tts = dialog.locator('[data-hem-home-field128="tts_engine"]')
    search = tts.get_by_role("searchbox")
    search.fill("sixth")
    expect(tts.locator('option:not([hidden])')).to_have_count(2)  # includes the saved choice
    assert tts.locator("select").input_value() == "tts.piper"
    native = dialog.locator('[data-hem-full-row127="select.home_language"]')
    # Native setting search must survive an unrelated HEM refresh and not write.
    search = native.get_by_role("searchbox")
    search.fill("fr")
    expect(native.locator('option:not([hidden])')).to_have_count(2)
    page.evaluate("card._renderContent(true)")
    expect(search).to_have_value("fr")
    expect(native.locator('option:not([hidden])')).to_have_count(2)
    assert native.locator("select").input_value() == "auto"
    dialog.locator('[data-hem-home-category128="targets"] > summary').click()
    dialog.locator('[data-hem-home-input128="pollen_avoid_ventilation"]').check()
    # A native HA refresh must NOT replace unsaved draft fields or create
    # a second category containing the same controls.
    page.evaluate("card._renderContent(true)")
    assert dialog.locator('[data-hem-home-input128="general_home_policy"]').input_value()=="all_home"
    assert dialog.locator('[data-hem-home-input128="general_away_cooldown_minutes"]').input_value()=="23"
    assert dialog.locator('[data-hem-home-input128="weather_entities"][value="weather.second"]').is_checked()
    assert dialog.locator('[data-hem-home-form-groups128] > details').count() == 4
    assert dialog.locator('[data-hem-full-row127="number.home_timeout"]').count()==1
    assert page.evaluate("nativeCalls.length") == 0
    expect(dialog.locator('[data-hem-home-save128]')).to_be_hidden()
    page.wait_for_function('card._homeSettingsDialog128.optionsAutosave?.dirty.size===0')
    assert page.evaluate('card._homeSettingsDialog128.finished') is False
    saved = page.evaluate("homeCalls.filter(c=>c.data?.weather_entities).at(-1).data")
    assert saved == {
      "weather_entities":["weather.home","weather.second"],
      "general_home_policy":"all_home","general_away_cooldown_minutes":23,
      "general_away_when_on":["input_boolean.vacation","binary_sensor.gate"],
      "general_away_when_off":["input_boolean.vacation","switch.spare_3"],
      "pollen_avoid_ventilation":True,"tts_engine":"tts.piper"
    }, saved
    assert page.evaluate("nativeCalls.length") == 0
    dialog.locator('[data-hem-home-close128]').last.click()
    expect(dialog).to_have_count(0)
    assert page.evaluate("homeCalls.filter(c=>c.method==='DELETE').length") == 1

    # Reopening uses fresh flow data, and registry controls are immediately writable.
    assert page.evaluate("card._openHomeSettings128()") is True
    page.wait_for_function("card._homeSettingsDialog128?.fullRegistry127?.length===4")
    dialog=page.locator("dialog.hem-home-options128")
    dialog.locator('[data-hem-full-category127="presence"] > summary').click()
    dialog.locator('[data-hem-full-value127="number.home_timeout"]').fill("45")
    dialog.locator('[data-hem-full-value127="number.home_timeout"]').dispatch_event('change')
    page.wait_for_function("nativeCalls.length===1")
    assert page.evaluate("nativeCalls[0]") == [
        "number","set_value",{"entity_id":"number.home_timeout","value":45}
    ]
    page.evaluate("card._renderContent(true)")
    expect(dialog).to_be_visible()
    assert dialog.locator('[data-hem-full-category127="presence"]').get_attribute("open") is not None
    dialog.locator('[data-hem-home-close128]').last.click()
    page.wait_for_function("homeCalls.some(c=>c.method==='DELETE')")

    # No non-admin access or guessed device registry owner.
    page.evaluate("card._hass.user.is_admin=false")
    assert page.evaluate("card._openHomeSettings128()") is False
    page.evaluate("card._hass.user.is_admin=true;card._homeDeviceId='foreign-device'")
    assert page.evaluate("card._openHomeSettings128()") is False

    # Open the dashboard card editor through Lovelace's actual entry point.
    page.evaluate("""() => {
      window.editor = customElements.get("home-environment-manager-card").getConfigElement();
      window.editorSources = Object.fromEntries(Array.from({length: 7}, (_, i) =>
        ["sensor.hem_" + i, {state: "on", attributes: {
          dashboard: {version: 1}, friendly_name: i === 4 ? "Δεύτερο σπίτι" : "Home " + i
        }}]));
      window.editorEdits = [];
      editor.addEventListener("config-changed", event => editorEdits.push(event.detail.config));
      editor.setConfig({entity: "sensor.hem_0", title: "Dashboard"});
      editor.hass = {language: "en", states: {
        ...Object.fromEntries(Object.entries(editorSources).slice(0, 5)),
        "sensor.foreign": {state: "on", attributes: {friendly_name: "Not HEM"}}
      }};
      document.body.appendChild(editor);
    }""")
    editor = page.locator("home-environment-manager-card-editor")
    search = editor.get_by_role("searchbox")
    select = editor.locator('[data-setting="entity"]')
    expect(search).to_be_hidden()  # five HEM sources; unrelated sensor does not count
    page.evaluate("""editor.hass = {...editor._hass, states: {...editor._hass.states,
      "sensor.hem_5": editorSources["sensor.hem_5"]}}""")
    expect(search).to_be_visible()  # exactly six HEM sources
    page.evaluate("editor.hass = {...editor._hass, states: {...editor._hass.states, ...editorSources}}")
    search.fill("ΔΕΥΤΕΡΟ")
    assert select.locator('option:not([hidden])').evaluate_all("options => options.map(o => o.value)") == [
        "sensor.hem_0", "sensor.hem_4"
    ]
    assert select.input_value() == "sensor.hem_0"
    page.evaluate("""() => {
      window.editorSearch = editor.shadowRoot.activeElement;
      editor.hass = {...editor._hass, states: {...editor._hass.states,
        "sensor.foreign": {state: "off", attributes: {}}
      }};
    }""")
    expect(search).to_have_value("ΔΕΥΤΕΡΟ")
    expect(search).to_be_focused()
    assert page.evaluate("editorSearch === editor.shadowRoot.activeElement")
    search.fill("SENSOR.HEM_6")
    assert select.locator('option:not([hidden])').evaluate_all("options => options.map(o => o.value)") == [
        "sensor.hem_0", "sensor.hem_6"
    ]
    search.fill("not a source")
    expect(editor.get_by_text("No matching entities")).to_be_visible()
    assert select.input_value() == "sensor.hem_0"
    assert page.evaluate("editorEdits") == []
    search.fill("sensor.hem_4")
    select.select_option("sensor.hem_4")
    assert page.evaluate("editorEdits") == [{"entity": "sensor.hem_4", "title": "Dashboard"}]
    search.fill("")
    expect(select.locator('option:not([hidden])')).to_have_count(8)
    page.evaluate("""() => {
      const {"sensor.hem_4": _, ...states} = editor._hass.states;
      editor.hass = {...editor._hass, states};
    }""")
    assert select.input_value() == "sensor.hem_4"  # an explicitly configured source can be temporarily unavailable
    search.fill("sensor.hem_4")
    expect(editor.get_by_text("No matching entities")).to_be_visible()
    assert page.evaluate("editorEdits.length") == 1

    assert not errors, errors
    browser.close()
print("PASS: Home settings, exact-device native settings, and searchable dashboard source editor")
