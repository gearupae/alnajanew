"""Predefined questions shown to the user before the drawing is analysed.

Edit this list to change what the estimator asks. The answers are sent to the
model along with the drawing so the estimate reflects the real building.
"""

PREDEFINED_QUESTIONS = [
    {
        'id': 'building_type',
        'text': 'What type of building / project is this? (e.g. villa, G+3 residential building, labour accommodation, factory)',
        'required': True,
    },
    {
        'id': 'floors',
        'text': 'How many floors / levels does the building have?',
        'required': True,
    },
    {
        'id': 'units',
        'text': 'How many apartments / units or gas appliances (cookers/burners) must be connected in total?',
        'required': True,
    },
    {
        'id': 'tank_size',
        'text': 'Required LPG storage tank size (e.g. 1000 LTR)? Leave blank if the drawing specifies it.',
        'required': False,
    },
    {
        'id': 'gas_detection',
        'text': 'Is a gas leak detection system required? (Yes / No)',
        'required': False,
    },
    {
        'id': 'extra_scope',
        'text': 'Any extra scope to include? (e.g. civil defence approval, fencing, painting, nitrogen testing)',
        'required': False,
    },
]
