# SPDX-License-Identifier: AGPL-3.0-or-later
"""#968 — the parked-car tap follows the bottom sheet, not a fixed height.

App 4.10.1 (@plainmad's Golf GTE Mk8 dump, 2026-11-29) puts a search bar and
favourites into the Map tab's collapsed bottom sheet, which now covers the map
from 865 of 1327 px down. "Vehicle location" centres the car in the part
above, and the dump shows the centred clickable at 400-472 px. The fixed
fraction of 0.43 taps at 570 px, below it.
"""
from pathlib import Path

from custom_components.vag_connect.companion.channel import CompanionChannel
from custom_components.vag_connect.companion.presets import PRESETS
from custom_components.vag_connect.companion.screen import UiNode, parse_ui_dump, tap_point_for

VW = PRESETS['volkswagen']
STEP = next(s for s in next(n for n in VW.nav_reads if n.name == 'parking_position').path
            if s.action == 'open_parking_marker')


def _inside(point, box):
    return box[0] <= point[0] <= box[2] and box[1] <= point[1] <= box[3]


# Bounds copied from the 4.10.1 Location dump (720 x 1480 screen).
MAP_4101 = UiNode('', 'Google Map', '', 'android.view.View', True, (0, 0, 720, 1327))
CAR_4101 = (330, 400, 390, 472)
TREE_4101 = [
    UiNode('catNavMapFragment', '', '', 'androidx.compose.ui.platform.ComposeView', False, (0, 0, 720, 1327)),
    UiNode('', '', '', 'android.widget.FrameLayout', True, (0, 0, 720, 1327)),
    MAP_4101,
    UiNode('', '', '', 'android.view.View', True, CAR_4101),
    UiNode('', '', '', 'android.view.View', True, (575, 613, 677, 715)),
    UiNode('', '', '', 'android.view.View', True, (0, 865, 720, 937)),
    UiNode('', 'Bottom sheet collapsed', '', 'android.view.View', False, (0, 894, 720, 937)),
    UiNode('', '', '', 'android.widget.EditText', True, (107, 922, 677, 1024)),
    UiNode('', '', '', 'android.view.View', True, (43, 1171, 677, 1264)),
    UiNode('cat_nav_map_tab_navigation', 'Map Tab', '', 'android.widget.FrameLayout', False, (180, 1346, 360, 1431)),
]


def test_4101_tap_lands_on_the_car_above_the_taller_sheet():
    node = CompanionChannel(object(), VW, time_fn=lambda: 0)._step_node(TREE_4101, STEP)
    assert node is MAP_4101
    assert not _inside(tap_point_for(node, STEP.tap_fraction), CAR_4101)  # the old point
    assert _inside(tap_point_for(node, STEP.tap_fraction, TREE_4101), CAR_4101)


def test_481_live_dump_still_lands_on_the_car():
    tree = parse_ui_dump((Path(__file__).parent / 'fixtures' / 'companion_parking'
                          / 'map_481.xml').read_text(encoding='utf-8'))
    node = CompanionChannel(object(), VW, time_fn=lambda: 0)._step_node(tree, STEP)
    car = (503, 824, 577, 913)  # the centred clickable on gszigethy's 4.8.1 capture
    assert _inside(tap_point_for(node, STEP.tap_fraction), car)
    assert _inside(tap_point_for(node, STEP.tap_fraction, tree), car)


def test_without_a_sheet_the_fraction_applies_as_before():
    rows = [MAP_4101, UiNode('', '', '', 'android.view.View', True, (43, 1171, 677, 1264)),
            UiNode('', '', '', 'android.view.View', True, (0, 100, 720, 200))]  # upper quarter
    assert tap_point_for(MAP_4101, STEP.tap_fraction, rows) == tap_point_for(MAP_4101, STEP.tap_fraction)
