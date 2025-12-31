def handler(event):
    print("HANDLER STARTED")
    print("EVENT:", event)

    return {
        "status": "ok",
        "message": "Handler is running",
        "input": event.get("input", {})
    }
