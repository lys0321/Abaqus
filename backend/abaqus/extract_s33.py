# -*- coding: utf-8 -*-
"""Executed with abaqus python; extract signed integration-point extrema."""
from __future__ import print_function

import json
from math import isinf, isnan
from abaqusConstants import INTEGRATION_POINT
from odbAccess import openOdb


def frame_extrema(frame, index):
    if 'S' not in frame.fieldOutputs:
        return None
    field = frame.fieldOutputs['S'].getSubset(position=INTEGRATION_POINT)
    if 'S33' not in field.componentLabels:
        return None
    scalar = field.getScalarField(componentLabel='S33')
    low, high, count = float('inf'), -float('inf'), 0
    for value in scalar.values:
        try:
            data = value.data
        except Exception:
            data = value.dataDouble
        number = float(data if isinstance(data, (int, float)) else data[0])
        if isinf(number) or isnan(number):
            raise RuntimeError('Invalid S33 integration point value in frame %d.' % index)
        low, high = min(low, number), max(high, number)
        count += 1
    if not count:
        return None
    return {'frame_index': index, 'increment': frame.incrementNumber, 'step_time': frame.frameValue,
            'min_mpa': low, 'max_mpa': high, 'value_count': count}


odb = openOdb(path='clamp.odb', readOnly=True)
try:
    frames = odb.steps['LOAD'].frames
    frame = frames[-1]
    if frame.frameValue < 0.999999:
        raise RuntimeError('The last ODB frame does not reach the full analysis load.')
    series = [record for index, output in enumerate(frames)
              for record in [frame_extrema(output, index)] if record is not None]
    final_index = len(frames) - 1
    if not series or series[-1]['frame_index'] != final_index:
        raise RuntimeError('No S33 integration point values were found in the final frame.')
    final = series[-1]
    with open('s33-extracted.json', 'w') as target:
        json.dump({'min_mpa': final['min_mpa'], 'max_mpa': final['max_mpa'],
                   'frame_index': final_index, 'frame_value': final['step_time'],
                   'load_frame_count': len(frames), 'load_frames': series}, target, allow_nan=False)
finally:
    odb.close()
