# hubspot.py

import json
import secrets
from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse
import httpx
import asyncio
import urllib.parse
import requests
from integrations.integration_item import IntegrationItem
from redis_client import add_key_value_redis, get_value_redis, delete_key_redis

CLIENT_ID = ''
CLIENT_SECRET = ''

REDIRECT_URI = 'http://localhost:8000/integrations/hubspot/oauth2callback'
SCOPES = 'crm.objects.contacts.read crm.objects.companies.read crm.objects.deals.read'

async def authorize_hubspot(user_id, org_id):
    state_data = {
        'state': secrets.token_urlsafe(32),
        'user_id': user_id,
        'org_id': org_id
    }
    #convert to JSON string - HubSpot will handle URL encoding
    encoded_state = json.dumps(state_data)

    #store state in Redis for 10 minutes
    await add_key_value_redis(f'hubspot_state:{org_id}:{user_id}', json.dumps(state_data), expire=600)

    # Build the authorization URL
    auth_url = (
        f'https://app.hubspot.com/oauth/authorize'
        f'?client_id={CLIENT_ID}'
        f'&redirect_uri={urllib.parse.quote(REDIRECT_URI)}'
        f'&scope={urllib.parse.quote(SCOPES)}'
        f'&state={urllib.parse.quote(encoded_state)}'
    )

    return auth_url

async def oauth2callback_hubspot(request: Request):
    """Handle the callback after user authorizes"""
    try:
        # Check for errors
        if request.query_params.get('error'):
            raise HTTPException(status_code=400, detail=request.query_params.get('error'))

        code = request.query_params.get('code')
        encoded_state = request.query_params.get('state')

        # The state comes back URL-encoded from HubSpot, so decode it first
        # Then parse the JSON
        decoded_state = urllib.parse.unquote(encoded_state)
        state_data = json.loads(decoded_state)

        original_state = state_data.get('state')
        user_id = state_data.get('user_id')
        org_id = state_data.get('org_id')

        # Verify state matches what we stored
        saved_state = await get_value_redis(f'hubspot_state:{org_id}:{user_id}')

        if not saved_state:
            raise HTTPException(status_code=400, detail='State not found in Redis.')

        saved_state_data = json.loads(saved_state)
        if original_state != saved_state_data.get('state'):
            raise HTTPException(status_code=400, detail='State does not match.')

        # Exchange code for access token
        async with httpx.AsyncClient() as client:
            token_response = await client.post(
                'https://api.hubapi.com/oauth/v1/token',
                data={
                    'grant_type': 'authorization_code',
                    'client_id': CLIENT_ID,
                    'client_secret': CLIENT_SECRET,
                    'redirect_uri': REDIRECT_URI,
                    'code': code
                },
                headers={
                    'Content-Type': 'application/x-www-form-urlencoded'
                }
            )

            # Check if token exchange was successful
            if token_response.status_code != 200:
                print(f"Token exchange failed: {token_response.text}")
                raise HTTPException(
                    status_code=400,
                    detail=f'Token exchange failed: {token_response.text}'
                )

        # Delete the state from Redis (cleanup)
        await delete_key_redis(f'hubspot_state:{org_id}:{user_id}')

        # Store credentials temporarily
        await add_key_value_redis(
            f'hubspot_credentials:{org_id}:{user_id}',
            json.dumps(token_response.json()),
            expire=600
        )

        print(f"Successfully stored credentials for user {user_id}")

        # Close the popup window
        close_window_script = """
        <html>
            <script>
                window.close();
            </script>
        </html>
        """
        return HTMLResponse(content=close_window_script)

    except json.JSONDecodeError as e:
        print(f"JSON decode error: {str(e)}, state was: {encoded_state}")
        raise HTTPException(status_code=500, detail=f"State decode error: {str(e)}")
    except Exception as e:
        # Log the error for debugging
        print(f"Error in oauth2callback_hubspot: {str(e)}")
        import traceback
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"OAuth callback error: {str(e)}")

async def get_hubspot_credentials(user_id, org_id):
    """Retrieve stored credentials"""
    credentials = await get_value_redis(f'hubspot_credentials:{org_id}:{user_id}')
    if not credentials:
        raise HTTPException(status_code=400, detail='No credentials found.')

    credentials = json.loads(credentials)
    await delete_key_redis(f'hubspot_credentials:{org_id}:{user_id}')

    return credentials

def create_integration_item_metadata_object(item_data, item_type):
    """Create IntegrationItem from HubSpot data"""
    properties = item_data.get('properties', {})

    # Get name based on object type
    if item_type == 'contact':
        name = f"{properties.get('firstname', '')} {properties.get('lastname', '')}".strip()
        if not name:
            name = properties.get('email', 'Unknown Contact')
    elif item_type == 'company':
        name = properties.get('name', 'Unknown Company')
    elif item_type == 'deal':
        name = properties.get('dealname', 'Unknown Deal')
    else:
        name = 'Unknown Item'

    integration_item = IntegrationItem(
        id=item_data.get('id'),
        type=item_type,
        name=name,
        creation_time=properties.get('createdate'),
        last_modified_time=properties.get('lastmodifieddate'),
    )

    return integration_item

async def get_items_hubspot(credentials):
    """Fetch contacts, companies, and deals from HubSpot"""
    credentials = json.loads(credentials)
    access_token = credentials.get('access_token')

    if not access_token:
        raise HTTPException(status_code=400, detail='No access token found in credentials')

    headers = {
        'Authorization': f'Bearer {access_token}',
        'Content-Type': 'application/json'
    }

    all_items = []

    # Fetch Contacts
    try:
        contacts_response = requests.get(
            'https://api.hubapi.com/crm/v3/objects/contacts',
            headers=headers,
            params={'limit': 100}
        )
        if contacts_response.status_code == 200:
            contacts = contacts_response.json().get('results', [])
            for contact in contacts:
                all_items.append(create_integration_item_metadata_object(contact, 'contact'))
            print(f"Fetched {len(contacts)} contacts")
        else:
            print(f"Error fetching contacts: {contacts_response.status_code} - {contacts_response.text}")
    except Exception as e:
        print(f"Error fetching contacts: {e}")

    # Fetch Companies
    try:
        companies_response = requests.get(
            'https://api.hubapi.com/crm/v3/objects/companies',
            headers=headers,
            params={'limit': 100}
        )
        if companies_response.status_code == 200:
            companies = companies_response.json().get('results', [])
            for company in companies:
                all_items.append(create_integration_item_metadata_object(company, 'company'))
            print(f"Fetched {len(companies)} companies")
        else:
            print(f"Error fetching companies: {companies_response.status_code} - {companies_response.text}")
    except Exception as e:
        print(f"Error fetching companies: {e}")

    # Fetch Deals
    try:
        deals_response = requests.get(
            'https://api.hubapi.com/crm/v3/objects/deals',
            headers=headers,
            params={'limit': 100}
        )
        if deals_response.status_code == 200:
            deals = deals_response.json().get('results', [])
            for deal in deals:
                all_items.append(create_integration_item_metadata_object(deal, 'deal'))
            print(f"Fetched {len(deals)} deals")
        else:
            print(f"Error fetching deals: {deals_response.status_code} - {deals_response.text}")
    except Exception as e:
        print(f"Error fetching deals: {e}")

    print(f'Total items fetched from HubSpot: {len(all_items)}')
    return all_items