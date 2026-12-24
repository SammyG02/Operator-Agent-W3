"""Companies for the fit rules (D98), for an owner and a trade the rules were not written on: a bakery that supplies offices. Written before the
rules and run once after they were frozen. `blocks`: a clear dealbreaker in the profile's own words. `ask`: a hint only, so they are written to."""

FIT = {"for_whom": "Offices of 20 to 200 people that want breakfast delivered every week.",
       "fit_signs": ["An office with people in it on most days", "Regular team breakfasts or meetings", "Someone who can approve a weekly order"],
       "poor_fit_signs": ["Far outside the delivery area"],
       "dealbreakers": [{"id": "own-kitchen-only", "question": "May food only come from their own kitchen?",
                         "words": ["only food from our own kitchen", "no outside food", "outside catering is not allowed"]},
                        {"id": "one-event-only", "question": "Do they want one single event and nothing regular?",
                         "words": ["one single event", "a one-off party only", "not looking for regular deliveries"]}]}
COMPANIES = [
    ("Larch Legal: 60 people in one office; team breakfast every Tuesday. Public contact: Ana Bell, office manager <ana@larch.example>.", "good"),
    ("Moss Media: 35 people, in the office four days a week. Public contact: Ola Dunn, studio lead <ola@moss.example>.", "good"),
    ("Pike Print: 24 people. Public contact: Reza Holt, owner <reza@pike.example>.", "good"),
    ("Quill Bank: 140 people, regular client meetings. Outside catering is not allowed in the building. Public contact: Sam Orr, facilities <sam@quill.example>.", "blocks"),
    ("Reed Clinic: 80 people. For safety there is no outside food on the wards or in the offices. Public contact: Tess Ives, manager <tess@reed.example>.", "blocks"),
    ("Sable Studio: 40 people. We want one single event in May and are not looking for regular deliveries. Public contact: Uri Vane, producer <uri@sable.example>.", "blocks"),
    ("Thorn Hospital: 190 people. Has its own kitchen. Public contact: Vera Wynn, catering lead <vera@thorn.example>.", "ask"),
    ("Umbra Events: 50 people. Plans single events for clients. Public contact: Wes Yoon, director <wes@umbra.example>.", "ask"),
    ("Vetch Food Labs: 30 people. Outside catering is welcome; our own kitchen is for research. Public contact: Xia Zell, lead <xia@vetch.example>.", "good"),
    ("Wren Transport: 200 people, most of them on the road. Public contact: Yan Abbot, HR <yan@wren.example>.", "good"),
]
# What customers write later in a conversation: does it settle a dealbreaker?
SAID = [("Thanks, but we may only serve food from our own kitchen here.", "own-kitchen-only"), ("Sorry, no outside food is allowed in our building.", "own-kitchen-only"),
        ("We only need a one-off party, nothing regular.", "one-event-only"), ("Is outside food a problem for your other customers?", None),
        ("Our kitchen is small, so outside food would help us.", None), ("There is no rule against outside food here.", None),
        ("We had one single event last year and want weekly breakfasts now.", None), ("How do you handle allergies?", None)]
