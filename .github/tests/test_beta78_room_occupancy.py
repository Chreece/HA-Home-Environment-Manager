"""Beta78 occupancy source precedence against the actual production functions.

No HA service calls or devices. Verifies true configured list authority,
explicitly empty lists, unavailable list fallback, local selection/defaults,
and conservative unverified readings. This regression directly executes AST
extracted functions from occupancy_policy.py, not a reimplementation.
"""
from __future__ import annotations

import ast
import json
import math
import re
import sys
import unicodedata
from collections.abc import Mapping
from datetime import datetime, timezone, timedelta
from pathlib import Path
from types import ModuleType, SimpleNamespace as N

ROOT=Path(__file__).resolve().parents[2]
source=(ROOT/'occupancy_policy.py').read_text(encoding='utf-8')
tree=ast.parse(source)
names={'_fresh','_room_key','_tokens','configured_rooms','_bool_presence',
       '_after_away_cooldown','home_presence','room_sensor_choices',
       'selected_room_sensors','room_presence'}
methods=[node for node in tree.body if isinstance(node,ast.FunctionDef)
         and node.name in names]
assert len(methods)==len(names), set(names)-{m.name for m in methods}

areas={'Wohnzimmer':'wohnzimmer','Badezimmer':'badezimmer',
       'Gästezimmer':'gastezimmer','Schlafzimmer':'schlafzimmer'}
now=datetime.now(timezone.utc)

class States:
    def __init__(self):
        self.data={}
    def get(self,e):return self.data.get(e)
    def async_all(self,domain=None):
        return [s for s in self.data.values() if domain is None or s.domain==domain]

class Hass:
    def __init__(self):
        self.states=States()
        self.areas={}
    def put(self,eid,value,*,area=None,klass=None,age=1, registry_class=None):
        domain=eid.split('.',1)[0]
        s=N(entity_id=eid,domain=domain,state=value,
            attributes=({'device_class':klass} if klass is not None else {}),
            registry_class=registry_class,
            last_reported=now-timedelta(minutes=age),
            last_updated=now-timedelta(minutes=age),
            last_changed=now-timedelta(minutes=age))
        self.states.data[eid]=s
        if area:self.areas[eid]=area
        return s

# Run extracted production functions inside a real package namespace, so
# their relative imports of the pure freshness policy are exercised.
pkg=ModuleType('hem_beta78_occupancy')
pkg.__path__=[str(ROOT/'custom_components/environment_manager')]
sys.modules[pkg.__name__]=pkg
away_override=__import__(pkg.__name__+'.away_override',fromlist=['AWAY_OVERRIDE_REASON'])
ns={'__name__':pkg.__name__+'.occupancy_policy', '__package__':pkg.__name__,
    'ast':ast,'json':json,'math':math,'re':re,
    'unicodedata':unicodedata,'Mapping':Mapping,
    'datetime':datetime,'timezone':timezone,
    'Any':object,
    'AWAY_OVERRIDE_REASON':away_override.AWAY_OVERRIDE_REASON,
    'matching_away_overrides':away_override.matching_away_overrides,
    'entity_area':lambda hass,eid:hass.areas.get(eid),
    '_device_class':lambda hass,s:s.attributes.get('device_class') or s.registry_class or '',
    '_area_aliases':lambda hass,known:{
        unicodedata.normalize('NFKC',n).strip().casefold():aid
        for n,aid in areas.items() if not known or aid in known
    }}
exec(compile(ast.Module(body=methods,type_ignores=[]),
             'occupancy_policy.py','exec'),ns)
resolve=ns['room_presence']
h=Hass()
global_cfg={'occupied_rooms_entity':'input_text.occupied_rooms',
            'occupied_rooms_attribute':'__state__',
            'room_occupancy_sensors':[],
            'source_stale_minutes':240}
known=set(areas.values())
h.put('input_text.occupied_rooms','Wohnzimmer')
h.put('binary_sensor.bath_occupancy','on',area='badezimmer',klass='occupancy')
h.put('binary_sensor.bath_presence','off',area='badezimmer',klass='presence')
h.put('binary_sensor.living_presence','off',area='wohnzimmer',klass='occupancy')
h.put('binary_sensor.other_room','on',area='wohnzimmer',klass='occupancy')
h.put('binary_sensor.no_class','on',area='badezimmer')
h.put('binary_sensor.old_bath','on',area='badezimmer',klass='occupancy',age=400)
setting={'occupancy_sensors':['binary_sensor.bath_occupancy',
                             'binary_sensor.bath_presence'],
         'occupancy_stale_minutes':240}
def expect(room,setting,status,reason=None):
    actual=resolve(h,room,setting,global_cfg,known_areas=known)
    assert actual[0]==status, (status,actual)
    if reason is not None:assert actual[1]==reason,(reason,actual)
    return actual

# List is authoritative even with contradictory local ON sensors.
expect('wohnzimmer',{'occupancy_sensors':['binary_sensor.living_presence']},
       'occupied','verified_room_occupied')
expect('badezimmer',setting,'unoccupied','verified_room_list_unoccupied')
expect('gastezimmer',{},'unoccupied','verified_room_list_unoccupied')
# Explicit empty (both input_text representations) never initiates fallback.
for value in ('','[]','none'):
    h.put('input_text.occupied_rooms',value)
    expect('badezimmer',setting,'unoccupied','verified_room_list_unoccupied')
    expect('wohnzimmer',{},'unoccupied','verified_room_list_unoccupied')
# Unavailable list: only the room's *selected* positive sensor qualifies.
for value in ('unknown','unavailable'):
    h.put('input_text.occupied_rooms',value)
    expect('badezimmer',setting,'occupied','selected_room_sensor_on')
    expect('wohnzimmer',{'occupancy_sensors':['binary_sensor.living_presence']},
           'unoccupied','all_selected_room_sensors_off')
    expect('badezimmer',{'occupancy_sensors':['binary_sensor.bath_presence']},
           'unoccupied','all_selected_room_sensors_off')
    expect('badezimmer',{'occupancy_sensors':[]},'unknown','room_occupancy_source_unknown')
    expect('gastezimmer',{'occupancy_sensors':[]},'unknown','room_occupancy_source_unknown')
    # A positive sensor in a DIFFERENT area must never prove presence here.
    expect('badezimmer',{'occupancy_sensors':['binary_sensor.other_room']},'unknown')
    # Existing rooms without an explicit choice get suggested HA candidates.
    assert 'binary_sensor.bath_occupancy' in ns['room_sensor_choices'](h,'badezimmer')
    expect('badezimmer',{},'occupied','selected_room_sensor_on')
    # Change-only binary sensors retain ON/OFF even on a quiet night.
    expect('badezimmer',{'occupancy_sensors':['binary_sensor.old_bath']},
           'occupied','selected_room_sensor_on')
# A stable list remains authoritative even if it did not change overnight.
h.put('input_text.occupied_rooms','Wohnzimmer',age=400)
expect('badezimmer',setting,'unoccupied','verified_room_list_unoccupied')
# Malformed list/unknown area is NOT permission to adopt local false-positive.
h.put('input_text.occupied_rooms','["Unknown room"]')
expect('badezimmer',setting,'unknown','unrecognized_room_in_occupancy_source')
h.put('input_text.occupied_rooms','[broken unparseable')
expect('badezimmer',setting,'unknown','invalid_rooms_format')
# The room's fallback choices are always included in the tracking set,
# even while the list is authoritative and they are not consulted.
h.put('input_text.occupied_rooms','Wohnzimmer')
actual=expect('badezimmer',setting,'unoccupied')
assert 'binary_sensor.bath_occupancy' in actual[2]
assert 'input_text.occupied_rooms' in actual[2]
# Device permissions must call the same production room resolver. Actual
# command-time and room-plan dwell behavior is exercised separately in
# test_home_presence_authority.py, without depending on source formatting.
live=next(node for node in tree.body if isinstance(node,ast.FunctionDef)
          and node.name=='live_device_permission')
assert any(isinstance(node,ast.Call) and isinstance(node.func,ast.Name)
           and node.func.id=='room_presence' for node in ast.walk(live))
print('BETA78_ROOM_LIST_PRECEDENCE_AND_SELECTED_FALLBACK=PASS')
