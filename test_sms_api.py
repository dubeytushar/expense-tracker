import os
import sys
import json
import datetime

# Add current directory to path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from main import app, db

def test_sms_endpoint():
    print("Initializing test client for Flask app...")
    client = app.test_client()

    print("\n--- Test Case 1: SMS with numeric timestamp ---")
    mock_payload_1 = {
        "sender": "HDFC-BANK",
        "body": "Alert: Rs.1200.00 spent on Credit Card ending 5432 at Star Bazaar on 2026-07-20.",
        "timestamp": 1784567890 # Epoch timestamp
    }
    
    response = client.post("/api/sms", json=mock_payload_1)
    print(f"Status Code: {response.status_code}")
    print(f"Response: {response.get_data(as_text=True)}")
    assert response.status_code == 200, "Test Case 1 failed: non-200 status code"
    data = json.loads(response.get_data(as_text=True))
    assert data["status"] == "success", "Test Case 1 failed: status is not success"
    assert data["transaction"]["amount"] == 1200.0, f"Expected amount 1200.0, got {data['transaction']['amount']}"
    assert "Star Bazaar" in data["transaction"]["merchant"], f"Expected Star Bazaar, got {data['transaction']['merchant']}"
    print("Test Case 1 PASSED!")

    print("\n--- Test Case 2: SMS with ISO timestamp and different fields ---")
    mock_payload_2 = {
        "from": "KOTAK-BANK",
        "body_of_sms": "Dear Customer, INR 550.00 debited from Account XX7722 to Zomato UPI on 2026-07-20 18:30:00.",
        "time": "2026-07-20T18:30:00"
    }
    
    response = client.post("/api/sms", json=mock_payload_2)
    print(f"Status Code: {response.status_code}")
    print(f"Response: {response.get_data(as_text=True)}")
    assert response.status_code == 200, "Test Case 2 failed: non-200 status code"
    data = json.loads(response.get_data(as_text=True))
    assert data["status"] == "success", "Test Case 2 failed: status is not success"
    assert data["transaction"]["amount"] == 550.0, f"Expected amount 550.0, got {data['transaction']['amount']}"
    assert "Zomato" in data["transaction"]["merchant"], f"Expected Zomato, got {data['transaction']['merchant']}"
    print("Test Case 2 PASSED!")

    print("\n--- Test Case 3: Ignored SMS (not a transaction) ---")
    mock_payload_3 = {
        "sender": "FRIEND",
        "body": "Hey, what are you doing tonight? Let's catch up!",
        "timestamp": datetime.datetime.now().isoformat()
    }
    
    response = client.post("/api/sms", json=mock_payload_3)
    print(f"Status Code: {response.status_code}")
    print(f"Response: {response.get_data(as_text=True)}")
    assert response.status_code == 200, "Test Case 3 failed: non-200 status code"
    data = json.loads(response.get_data(as_text=True))
    assert data["status"] == "ignored", "Test Case 3 failed: status is not ignored"
    print("Test Case 3 PASSED!")

    print("\nAll SMS integration tests PASSED successfully!")

if __name__ == "__main__":
    test_sms_endpoint()
