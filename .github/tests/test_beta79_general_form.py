"""Beta79 consolidated General settings uses actual RoomSetupMixin method.

Smoke tests schema completeness, pollen/threshold storage, invalid ranges and
that opening the form itself does not mutate configuration. No service calls.
"""
import ast,asyncio,copy,sys,types
from pathlib import Path
from types import SimpleNamespace as N

ROOT=Path(__file__).resolve().parents[2]
tree=ast.parse((ROOT/'room_setup.py').read_text(encoding='utf-8'))
klass=next(x for x in tree.body if isinstance(x,ast.ClassDef) and x.name=='RoomSetupMixin')
node=next(x for x in klass.body if isinstance(x,ast.AsyncFunctionDef) and x.name=='async_step_setup_general')
keys={}
class P:
    @staticmethod
    def Schema(x):return x
class Selectors:
    class NumberSelectorMode:
        BOX='box'
    def NumberSelectorConfig(self,**kw):return kw
    def NumberSelector(self,config):return ('number',config)
    def BooleanSelector(self):return ('bool',)
    def TimeSelector(self):return ('time',)
sel=Selectors()
def field(k,v):
    keys[k]=v
    return k
def select(items,**kwargs):return ('select',items)
configkeys={
'CONF_WEATHER':'weather_entities','CONF_OUTDOOR':'outdoor_sensors',
'CONF_WARNINGS':'weather_warnings','CONF_NOTIFY_TARGETS':'notify_entities',
'CONF_MEDIA_PLAYERS':'media_players','CONF_TTS_ENGINE':'tts_engine',
'CONF_AI_AGENT':'ai_conversation_agent','CONF_LANGUAGE':'language',
'CONF_USE_MOLD':'use_mold_indicator','CONF_AWAY_WINDOWS_ALERT':'away_open_window_alert',
'CONF_AWAY_WINDOWS_PERSONS':'away_windows_target_people',
'CONF_AWAY_WINDOWS_DELIVERY':'away_windows_delivery_channels',
'CONF_HUB':'use_announcement_hub','CONF_OCCUPANCY_GLOBAL':'occupancy_global',
'CONF_ENVIRONMENT_GLOBAL':'environment_global','CONF_THRESHOLDS':'thresholds',
'CONF_WINDOW_OPEN_TIMEOUT_MINUTES':'window_open_timeout_minutes',
'DEFAULT_WINDOW_OPEN_TIMEOUT_MINUTES':5,'MAX_WINDOW_OPEN_TIMEOUT_MINUTES':30,
'CONF_WINDOW_CLOSE_COOLDOWN_MINUTES':'window_close_cooldown_minutes',
'DEFAULT_WINDOW_CLOSE_COOLDOWN_MINUTES':5,'MAX_WINDOW_CLOSE_COOLDOWN_MINUTES':60,
'CONF_QUIET_HOURS_ENABLED':'quiet_hours_enabled',
'CONF_SHOW_ROOM_SMILEYS':'show_room_smileys',
'CONF_QUIET_HOURS_START':'quiet_hours_start','CONF_QUIET_HOURS_END':'quiet_hours_end',
'DEFAULT_QUIET_HOURS_START':'22:00:00','DEFAULT_QUIET_HOURS_END':'08:00:00',
}
limits={
'outdoor_aqi':50.,'outdoor_co2':800.,'outdoor_pm25':15.,'outdoor_pm10':45.,
'outdoor_voc':500.,'outdoor_voc_parts':500.,'outdoor_no2':25.,'outdoor_o3':100.,
'outdoor_so2':40.,'indoor_aqi':100.,'indoor_co2':1000.,'indoor_pm25':25.,
' indoor_pm10'.strip():45.,'indoor_voc':500.,'indoor_voc_parts':500.,
'indoor_humidity':65.,'indoor_mold':70.,'min_outdoor_temp':5.,
'max_outdoor_temp':32.,'max_outdoor_humidity':85.,'max_wind_kmh':35.,
'max_age_minutes':90.,
}
pkg=types.ModuleType('beta79_general');pkg.__path__=[str(ROOT/'custom_components/environment_manager')]
languages=types.ModuleType('beta79_general.languages')
languages.SUPPORTED_LANGUAGE_TAGS=('en','el')
languages.normalize_announcement_language=lambda x:x if x in ('auto','en','el') else None
ai=types.ModuleType('beta79_general.ai_rewrite')
ai.DEFAULT_AGENT='none'
hub=types.ModuleType('beta79_general.hub_delivery')
hub.hub_installed=lambda hass:False
discovery=types.ModuleType('beta79_general.discovery')
discovery.er=N(async_get=lambda hass:hass.entity_registry)
discovery.HomeAssistant=object
pressure=next(n for n in ast.parse((ROOT/'discovery.py').read_text()).body
              if isinstance(n,ast.FunctionDef) and n.name=='is_pressure_sensor')
exec(compile(ast.Module([pressure],type_ignores=[]),'discovery.py','exec'),discovery.__dict__)
room_sources=types.ModuleType('beta79_general.room_sources')
room_sources.label=lambda hass, entity:entity
room_sources.native=lambda hass, entity:entity != "switch.hem_internal"
sys.modules.update({
 'beta79_general':pkg,'beta79_general.languages':languages,
 'beta79_general.ai_rewrite':ai,
 'beta79_general.hub_delivery':hub,
 'beta79_general.discovery':discovery,'beta79_general.room_sources':room_sources,
})
ns={'__name__':'beta79_general.room_setup','__package__':'beta79_general',
    'Any':object,'selector':sel,'probatio':P,'field':field,'select':select,
    'deepcopy':copy.deepcopy,'math':__import__('math'),
    '_merge':lambda base,edited,current:edited,'DEFAULT_THRESHOLDS':limits}
ns.update(configkeys)
exec(compile(ast.Module(body=[node],type_ignores=[]),'room_setup.py','exec'),ns)
real=ns['async_step_setup_general']

class UI:
    def __init__(self):
        self._values={
          'weather_entities':['weather.home'],
          'outdoor_sensors':['sensor.outdoor'],
          'weather_warnings':[],
          'notify_entities':[],
          'media_players':[],
          'tts_engine':None,
          'ai_conversation_agent':'none',
          'language':'auto',
          'use_mold_indicator':False,
          'away_open_window_alert':False,
          'occupancy_global':{
            'occupied_rooms_entity':'input_text.occupied_rooms',
            'occupied_rooms_attribute':'',
            'source_stale_minutes':120,
            'home_policy':'any_home',
          },
          'environment_global':{
            'pollen_entities':[], 'pollen_high_from':3.,
            'pollen_max_scale':5.,'pollen_avoid_ventilation':False,
          },
          'thresholds':copy.deepcopy(limits),
        }
        self.config_entry=N(data={},options=copy.deepcopy(self._values))
        states = [
            N(entity_id="input_boolean.vacation", state="on"),
            N(entity_id="binary_sensor.gate", state="off"),
            N(entity_id="sensor.temperature", state="20"),
            N(entity_id="switch.hem_internal", state="on"),
        ]
        self.hass=N(states=N(get=lambda entity:None,async_all=lambda:states),
                    entity_registry=N(async_get=lambda entity:None))
        self._setup_order=[];self._setup_index=0;self._editing=True
        self._setup_base=copy.deepcopy(self._values)
        self.saved=0
    def _general_options(self):
        return {
          'weather_entities':[{'value':'weather.home'}],
          'outdoor_sensors':[{'value':'sensor.outdoor'}],
          'weather_warnings':[],
          'notify_entities':[],
          'media_players':[],
          'tts_engine':[{'value':'none'}],
          'ai_conversation_agent':[{'value':'none'}],
          'pollen_entities':[],
          'general_room_occupancy_sensors':[],
          'general_home_trackers':[{'value':'person.anna'}, {'value':'sensor.count'}],
          'general_occupied_rooms_entity':[
               {'value':'none'},{'value':'input_text.occupied_rooms'}],
          'general_sleep_rooms_entity':[{'value':'none'}],
          'general_wake_alarm_entity':[{'value':'none'},{'value':'sensor.next_alarm'}],
          'general_wake_lead_minutes_entity':[{'value':'none'},{'value':'input_number.minutes'}],
          'away_windows_target_people':[],
          'away_windows_delivery_channels':[{'value':'mobile_notification'}],
        }
    def _room_attribute_options(self,hass,entity):
        return [{'value':'__state__'}]
    def async_show_form(self,**kw):return kw
    def async_abort(self,reason):return {'abort':reason}
    async def _finish(self):
        self.saved+=1
        return {'saved':copy.deepcopy(self._values)}

async def run():
    ui=UI()
    page=await real(ui)
    assert page['step_id']=='setup_general'
    assert ui.saved==0
    assert all('global_threshold_'+k in page['data_schema'] for k in limits)
    assert all(k in page['data_schema'] for k in (
       'general_occupied_rooms_entity','general_sleep_rooms_entity',
       'general_home_trackers',
       'general_home_policy','general_source_stale_minutes',
       'pollen_high_from','pollen_max_scale','pollen_avoid_ventilation',
       'weather_entities','outdoor_sensors','notify_entities',
    ))
    assert 'general_room_occupancy_sensors' not in page['data_schema'], (
        "Room-presence sensors must be configured per room, not Home"
    )
    assert keys['global_threshold_indoor_humidity']==65.
    assert keys['general_source_stale_minutes']==120
    new=await real(ui,{
      'global_threshold_indoor_humidity':62.,
      'general_source_stale_minutes':90.,
      'pollen_high_from':2.,
      'pollen_max_scale':7.,
      'pollen_avoid_ventilation':True,
    })
    assert ui.saved==1,new
    saved=new['saved']
    assert saved['thresholds']['indoor_humidity']==62.
    assert saved['thresholds']['indoor_co2']==1000.
    assert saved['occupancy_global']['source_stale_minutes']==90.
    assert saved['environment_global']['pollen_high_from']==2.
    assert saved['environment_global']['pollen_max_scale']==7.
    assert saved['environment_global']['pollen_avoid_ventilation'] is True
    invalid=UI()
    bad=await real(invalid,{'global_threshold_min_outdoor_temp':50.})
    assert bad['errors']['global_threshold_min_outdoor_temp']=='temperature_range',bad['errors']
    assert invalid.saved==0
    assert keys['general_occupied_radius_m'] == keys['general_arrival_radius_m'] == 0
    assert keys['general_proximity_trackers'] == []
    proposed = {'general_occupied_radius_m': 500, 'general_arrival_radius_m': 5000,
                'general_proximity_trackers': ['person.anna']}
    geo = UI()
    out = (await real(geo, proposed))['saved']['occupancy_global']
    assert (out['occupied_radius_m'], out['arrival_radius_m'], out['proximity_trackers']) == (500, 5000, ['person.anna'])
    geo._values['occupancy_global']['proximity_trackers'].append('device_tracker.old')
    partial = (await real(geo, {'general_proximity_trackers': ['person.anna']}))['saved']['occupancy_global']
    assert partial['proximity_trackers'] == ['person.anna']
    cleared = (await real(geo, {'general_proximity_trackers': []}))['saved']['occupancy_global']
    assert (cleared['proximity_trackers'], cleared['occupied_radius_m'], cleared['arrival_radius_m']) == ([], 500, 5000)
    for name, val in [('general_occupied_radius_m', -1), ('general_arrival_radius_m', True),
                      ('general_proximity_trackers', ['sensor.count'])]:
        broken = UI()
        result = await real(broken, {**proposed, name: val})
        assert name in result['errors'] and broken.saved == 0
    away = UI()
    on, off = 'general_away_when_on', 'general_away_when_off'
    form = (await real(away))['data_schema']
    for key in (on, off):
        assert {item['value'] for item in form[key][1]} == {
            "input_boolean.vacation", "binary_sensor.gate"}
    saved = (await real(away, {on: ["input_boolean.vacation"]*2,
                              off: ["binary_sensor.gate"]}))['saved']
    assert saved['occupancy_global']["away_when_on"] == ["input_boolean.vacation"]
    assert saved['occupancy_global']["away_when_off"] == ["binary_sensor.gate"]
    assert on in (await real(away, {on: ["sensor.temperature"]}))['errors']
    cleared = (await real(away, {on: [], off: []}))['saved']['occupancy_global']
    assert cleared["away_when_on"] == cleared["away_when_off"] == []
    print('BETA79_GENERAL_CONSOLIDATED_SCHEMA_AND_VALIDATION=PASS')

asyncio.run(run())
