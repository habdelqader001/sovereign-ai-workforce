"""What the sandbox of this machine can do beyond plain Python, and how a run gets an ability it lacks.

  catalog.py   the tools that can be added: fixed names, fixed sources, fixed versions
  setup.py     adding and removing one: a new sandbox image, built with none of the user's files in reach
  session.py   what a run does when something is missing: ask, add it and go on, or say what stays undone
  own.py       tools a run writes for itself: they live in that run's own container and are wiped with the run
"""
