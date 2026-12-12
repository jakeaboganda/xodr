# /// script
# requires-python = ">=3.12"
# ///
"""Asks esmini's road manager for the points xodr-eval sampled.

usage: ESMINI_BIN=DIR uv run eval/esmini.py RESULTS.jsonl OUT.jsonl START

DIR holds libesminiRMLib.so from an esmini release. Writes one line per
map, with esmini's answer in step with each sample. run.py supervises it,
since esmini can crash on a bad map.
"""

import ctypes
import json
import os
import sys

LIB = os.path.join(os.environ["ESMINI_BIN"], "libesminiRMLib.so")


class Position(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_double), ("y", ctypes.c_double), ("z", ctypes.c_double),
        ("h", ctypes.c_double), ("p", ctypes.c_double), ("r", ctypes.c_double),
        ("hRelative", ctypes.c_double), ("roadId", ctypes.c_uint32), ("junctionId", ctypes.c_uint32),
        ("laneId", ctypes.c_int), ("laneOffset", ctypes.c_double), ("s", ctypes.c_double),
    ]


def library():
    lib = ctypes.CDLL(LIB)
    lib.RM_GetRoadIdFromString.restype = ctypes.c_uint32
    lib.RM_GetRoadLength.restype = ctypes.c_double
    lib.RM_GetRoadLength.argtypes = [ctypes.c_uint32]
    lib.RM_SetLanePosition.argtypes = [ctypes.c_int, ctypes.c_uint32, ctypes.c_int, ctypes.c_double, ctypes.c_double, ctypes.c_bool]
    lib.RM_SetRoadPosition.argtypes = [ctypes.c_int, ctypes.c_uint32, ctypes.c_double, ctypes.c_double, ctypes.c_bool]
    lib.RM_SetOptionPersistent(b"disable_stdout")
    lib.RM_SetOptionPersistent(b"disable_log")
    return lib


def main():
    results, out_path, start = sys.argv[1], sys.argv[2], int(sys.argv[3])
    lib = library()
    data = Position()
    out = open(out_path, "a")
    for n, line in enumerate(open(results)):
        if n < start:
            continue
        rec = json.loads(line)
        answer = {"file": rec["file"]}
        if lib.RM_Init(rec["file"].encode()) < 0:
            answer["status"] = "error"
        else:
            answer["status"] = "ok"
            answer["roads"] = lib.RM_GetNumberOfRoads()
            handle = lib.RM_CreatePosition()
            ids, lengths = {}, {}

            def rid(name):
                if name not in ids:
                    ids[name] = lib.RM_GetRoadIdFromString(name.encode())
                    lengths[name] = lib.RM_GetRoadLength(ids[name])
                return ids[name]

            road, lane = [], []
            for s in rec.get("road_samples", []):
                ok = lib.RM_SetRoadPosition(handle, rid(s["road"]), s["s"], s["t"], True)
                lib.RM_GetPositionData(handle, ctypes.byref(data))
                road.append([ok, data.x, data.y, data.z, data.h, lengths[s["road"]]])
            for s in rec.get("queries", {}).get("lane_samples", []):
                ok = lib.RM_SetLanePosition(handle, rid(s["road"]), s["lane"], 0.0, s["s"], True)
                lib.RM_GetPositionData(handle, ctypes.byref(data))
                lane.append([ok, data.x, data.y, data.z])
            answer["road"], answer["lane"] = road, lane
            lib.RM_Close()
        out.write(json.dumps(answer) + "\n")
        out.flush()


main()
