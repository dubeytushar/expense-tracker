import os
import sys
import json

# Add current directory to path
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

from main import extract_transaction_from_text, get_gemini_response

def test_gemini_and_extraction():
    print("Testing get_gemini_response directly...")
    try:
        test_prompt = "Say hello and confirm you are Gemini 3.5 Flash"
        response = get_gemini_response(test_prompt)
        print(f"Direct Response: {response}")
    except Exception as e:
        print(f"Direct Response failed: {e}")

    print("\nTesting extract_transaction_from_text with mock transaction...")
    try:
        mock_text = "Your account XX1234 was debited Rs. 450.00 for a purchase at Amazon India on 20-Jul-2026."
        result = extract_transaction_from_text(mock_text)
        print(f"Extracted JSON Result:\n{json.dumps(result, indent=2)}")
        
        if result.get("is_transaction") is True and result.get("amount") == 450.0:
            print("\nSUCCESS: Gemini 3.5 Flash successfully extracted the transaction details!")
        else:
            print("\nWARNING: Extraction returned success but unexpected fields/values.")
    except Exception as e:
        print(f"Extraction failed: {e}")

if __name__ == "__main__":
    test_gemini_and_extraction()
