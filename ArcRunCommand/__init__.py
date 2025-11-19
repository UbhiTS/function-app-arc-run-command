import logging
import json
import os
import io
from datetime import datetime
import azure.functions as func
from azure.identity import DefaultAzureCredential
from azure.storage.blob import BlobServiceClient
import pandas as pd
import requests
import time


def main(req: func.HttpRequest) -> func.HttpResponse:
    logging.info('Azure Arc Run Command function triggered.')

    try:
        # Get configuration from environment variables
        subscription_id = os.environ.get('AZURE_SUBSCRIPTION_ID')
        storage_connection_string = os.environ.get('AZURE_STORAGE_CONNECTION_STRING')
        container_name = os.environ.get('BLOB_CONTAINER_NAME', 'arc-run-command-outputs')
        csv_blob_name = os.environ.get('CSV_BLOB_NAME', 'servers.csv')
        
        if not subscription_id or not storage_connection_string:
            return func.HttpResponse(
                "Missing required configuration. Please set AZURE_SUBSCRIPTION_ID and AZURE_STORAGE_CONNECTION_STRING.",
                status_code=400
            )

        # Initialize Azure clients
        credential = DefaultAzureCredential()
        blob_service_client = BlobServiceClient.from_connection_string(storage_connection_string)
        
        # Get access token for Azure Resource Manager
        token = credential.get_token("https://management.azure.com/.default")
        headers = {
            "Authorization": f"Bearer {token.token}",
            "Content-Type": "application/json"
        }
        
        # Read server list from CSV in blob storage
        container_client = blob_service_client.get_container_client(container_name)
        
        # Ensure container exists
        try:
            container_client.get_container_properties()
        except Exception:
            container_client.create_container()
            logging.info(f"Created container: {container_name}")
        
        # Download and read CSV
        blob_client = container_client.get_blob_client(csv_blob_name)
        try:
            csv_data = blob_client.download_blob().readall()
            df = pd.read_csv(io.BytesIO(csv_data))
        except Exception as e:
            return func.HttpResponse(
                f"Error reading CSV file '{csv_blob_name}' from blob storage: {str(e)}",
                status_code=400
            )
        
        if 'server_name' not in df.columns:
            return func.HttpResponse(
                "CSV file must contain a 'server_name' column.",
                status_code=400
            )
        
        if 'resource_group' not in df.columns:
            return func.HttpResponse(
                "CSV file must contain a 'resource_group' column.",
                status_code=400
            )
        
        if 'command' not in df.columns:
            return func.HttpResponse(
                "CSV file must contain a 'command' column.",
                status_code=400
            )
        
        if 'location' not in df.columns:
            return func.HttpResponse(
                "CSV file must contain a 'location' column.",
                status_code=400
            )

        # Execute Run Command on each server
        results = []
        timestamp = datetime.utcnow().strftime('%Y%m%d_%H%M%S')
        
        # Step 1: Initiate all run commands asynchronously
        initiated_commands = []
        
        for index, row in df.iterrows():
            server_name = row['server_name']
            resource_group = row['resource_group']
            command_script = row['command']
            location = row['location']
            logging.info(f"Initiating command for: {server_name} in resource group: {resource_group}, location: {location}")
            
            try:
                # Execute Run Command using REST API
                run_command_name = f"run-command-{timestamp}-{server_name}"
                run_command_url = f"https://management.azure.com/subscriptions/{subscription_id}/resourceGroups/{resource_group}/providers/Microsoft.HybridCompute/machines/{server_name}/runCommands/{run_command_name}?api-version=2025-01-13"
                
                run_command_body = {
                    "location": location,
                    "properties": {
                        "source": {
                            "script": command_script
                        },
                        "asyncExecution": True,
                        "timeoutInSeconds": 3600
                    }
                }
                
                # Start the run command (PUT request to create/update)
                response = requests.put(run_command_url, headers=headers, json=run_command_body)
                
                logging.info(f"Run command initiated for {server_name}: HTTP {response.status_code}")
                
                if response.status_code in [200, 201, 202]:
                    initiated_commands.append({
                        'server_name': server_name,
                        'resource_group': resource_group,
                        'command': command_script,
                        'url': run_command_url
                    })
                    logging.info(f"Successfully initiated run command for {server_name}")
                else:
                    logging.error(f"Failed to initiate command for {server_name}: HTTP {response.status_code} - {response.text}")
                    results.append({
                        'server_name': server_name,
                        'resource_group': resource_group,
                        'command': command_script,
                        'timestamp': timestamp,
                        'status': 'Failed',
                        'output': '',
                        'error': f"Failed to initiate: HTTP {response.status_code}: {response.text}"
                    })
                    
            except Exception as e:
                error_msg = str(e)
                logging.error(f"Error initiating command on {server_name}: {error_msg}")
                results.append({
                    'server_name': server_name,
                    'resource_group': resource_group,
                    'command': command_script,
                    'timestamp': timestamp,
                    'status': 'Failed',
                    'output': '',
                    'error': f"Initiation error: {error_msg}"
                })
        
        logging.info(f"Initiated {len(initiated_commands)} run commands. Now waiting for completion...")
        
        # Step 2: Wait for all initiated commands to complete
        for cmd_info in initiated_commands:
            server_name = cmd_info['server_name']
            resource_group = cmd_info['resource_group']
            command_script = cmd_info['command']
            run_command_url = cmd_info['url']
            
            try:
                # Wait for provisioning to complete
                max_provisioning_attempts = 60
                provisioning_attempt = 0
                provisioning_state = ''
                
                logging.info(f"Waiting for provisioning to complete for {server_name}")
                
                while provisioning_attempt < max_provisioning_attempts:
                    time.sleep(5)
                    result_response = requests.get(run_command_url, headers=headers)
                    
                    if result_response.status_code == 200:
                        result_data = result_response.json()
                        provisioning_state = result_data.get('properties', {}).get('provisioningState', '')
                        logging.info(f"Provisioning attempt {provisioning_attempt}: {server_name} state: {provisioning_state}")
                        
                        if provisioning_state == 'Succeeded':
                            logging.info(f"Provisioning succeeded for {server_name}, now waiting for execution")
                            break
                        elif provisioning_state in ['Failed', 'Canceled']:
                            logging.error(f"Provisioning failed for {server_name}: {provisioning_state}")
                            break
                    
                    provisioning_attempt += 1
                
                # Wait for execution to complete
                if provisioning_state == 'Succeeded':
                    max_execution_attempts = 120
                    execution_attempt = 0
                    
                    logging.info(f"Waiting for execution to complete for {server_name}")
                    
                    while execution_attempt < max_execution_attempts:
                            time.sleep(5)
                            result_response = requests.get(run_command_url, headers=headers)
                            
                            if result_response.status_code == 200:
                                result_data = result_response.json()
                                properties = result_data.get('properties', {})
                                instance_view = properties.get('instanceView', {})
                                execution_state = instance_view.get('executionState', '')
                                
                                logging.info(f"Execution attempt {execution_attempt}: {server_name} execution state: {execution_state}")
                                
                                if execution_state in ['Succeeded', 'Failed', 'Canceled', 'TimedOut']:
                                    logging.info(f"Execution completed for {server_name} with state: {execution_state}")
                                    break
                            
                            execution_attempt += 1
                    while execution_attempt < max_execution_attempts:
                        time.sleep(5)
                        result_response = requests.get(run_command_url, headers=headers)
                        
                        if result_response.status_code == 200:
                            result_data = result_response.json()
                            properties = result_data.get('properties', {})
                            instance_view = properties.get('instanceView', {})
                            execution_state = instance_view.get('executionState', '')
                            
                            logging.info(f"Execution attempt {execution_attempt}: {server_name} execution state: {execution_state}")
                            
                            if execution_state in ['Succeeded', 'Failed', 'Canceled', 'TimedOut']:
                                logging.info(f"Execution completed for {server_name} with state: {execution_state}")
                                break
                        
                        execution_attempt += 1
                    
                    # Get final result
                    result_response = requests.get(run_command_url, headers=headers)
                    if result_response.status_code == 200:
                        result_data = result_response.json()
                    else:
                        logging.error(f"Failed to get final result for {server_name}: {result_response.status_code}")
                        result_data = {}
                else:
                    # Provisioning didn't succeed, get whatever data we have
                    result_response = requests.get(run_command_url, headers=headers)
                    if result_response.status_code == 200:
                        result_data = result_response.json()
                    else:
                        result_data = {}
                
                # Extract output and error from result
                properties = result_data.get('properties', {})
                instance_view = properties.get('instanceView', {})
                
                # Try multiple paths to get output
                output = (instance_view.get('output') or 
                         instance_view.get('executionMessage') or
                         properties.get('output') or '')
                
                error_info = instance_view.get('error', {})
                error_msg = instance_view.get('errorMessage', '')
                
                if isinstance(error_info, dict):
                    error = error_info.get('message', '') or error_msg
                else:
                    error = str(error_info) if error_info else error_msg
                
                # Check execution state for status
                execution_state = instance_view.get('executionState', '')
                final_status = 'Success' if execution_state == 'Succeeded' else ('Failed' if execution_state in ['Failed', 'TimedOut', 'Canceled'] else 'Unknown')
                
                # Log the raw data for debugging
                logging.info(f"Final result for {server_name}: execution_state={execution_state}, output length={len(str(output))}")
                
                # Prepare result data
                output_data = {
                    'server_name': server_name,
                    'resource_group': resource_group,
                    'command': command_script,
                    'timestamp': timestamp,
                    'status': final_status,
                    'output': str(output),
                    'error': str(error),
                    'raw_response': result_data
                }
                
                results.append(output_data)
                
                # Store individual result in blob storage
                result_blob_name = f"outputs/{timestamp}/{server_name}_output.json"
                result_blob_client = container_client.get_blob_client(result_blob_name)
                result_blob_client.upload_blob(
                    json.dumps(output_data, indent=2),
                    overwrite=True
                )
                
                logging.info(f"Successfully executed command on {server_name}")
                
            except Exception as e:
                error_msg = str(e)
                logging.error(f"Error executing command on {server_name}: {error_msg}")
                
                error_data = {
                    'server_name': server_name,
                    'resource_group': resource_group,
                    'command': command_script,
                    'timestamp': timestamp,
                    'status': 'Failed',
                    'output': '',
                    'error': error_msg
                }
                
                results.append(error_data)
                
                # Store error in blob storage
                error_blob_name = f"outputs/{timestamp}/{server_name}_error.json"
                error_blob_client = container_client.get_blob_client(error_blob_name)
                error_blob_client.upload_blob(
                    json.dumps(error_data, indent=2),
                    overwrite=True
                )
        
        # Store summary results
        summary_blob_name = f"outputs/{timestamp}/summary.json"
        summary_blob_client = container_client.get_blob_client(summary_blob_name)
        summary_blob_client.upload_blob(
            json.dumps(results, indent=2),
            overwrite=True
        )
        
        logging.info(f"Completed processing {len(results)} servers")
        
        return func.HttpResponse(
            json.dumps({
                'message': f'Successfully processed {len(results)} servers',
                'timestamp': timestamp,
                'results': results
            }, indent=2),
            mimetype="application/json",
            status_code=200
        )

    except Exception as e:
        logging.error(f"Unexpected error: {str(e)}")
        return func.HttpResponse(
            f"An error occurred: {str(e)}",
            status_code=500
        )
