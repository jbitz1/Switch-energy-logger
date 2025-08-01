import meraki
import os
import time
from datetime import datetime, timedelta
import csv
import argparse # For command-line argument parsing
import logging # For structured logging
from functools import wraps # For retry decorator
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()


MERAKI_API_KEY = os.getenv('MERAKI_API_KEY')
MERAKI_ORG_ID = os.getenv('MERAKI_ORG_ID')

# Logging interval: How often to fetch data from the Meraki API (in minutes).
# Be mindful of Meraki API rate limits (typically 10 requests/second per organization).
# For energy data, polling every 5-15 minutes is usually sufficient.
LOG_INTERVAL_MINUTES = 5

# Output file for collected data (if not sending to a database)
OUTPUT_CSV_FILENAME = "meraki_switch_energy_log.csv"

# --- END CONFIGURATION SECTION ---


# --- Logging Setup ---
logging.basicConfig(
    level=logging.INFO, # Set to INFO, DEBUG, WARNING, ERROR, CRITICAL
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.StreamHandler(), # Log to console
        logging.FileHandler("meraki_collector.log") # Log to a file
    ]
)

# --- Retry Decorator for API Calls ---
def retry(max_attempts=3, delay_seconds=5, backoff_factor=2):
    """
    Decorator to retry a function call with exponential backoff.
    """
    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            for attempt in range(max_attempts):
                try:
                    return func(*args, **kwargs)
                except meraki.APIError as e:
                    logging.error(f"API Error (Attempt {attempt + 1}/{max_attempts}): {e}")
                    if attempt < max_attempts - 1:
                        sleep_time = delay_seconds * (backoff_factor ** attempt)
                        logging.info(f"Retrying in {sleep_time:.1f} seconds...")
                        time.sleep(sleep_time)
                    else:
                        logging.error(f"Max retries reached for API call. Giving up.")
                        # --- YOUR ACTION: Implement Alerting Here ---
                        # Example: send_email_alert("Meraki API Failure", f"Failed to fetch data after {max_attempts} attempts: {e}")
                        raise # Re-raise the last exception if all attempts fail
                except Exception as e:
                    logging.error(f"Unexpected error (Attempt {attempt + 1}/{max_attempts}): {e}")
                    if attempt < max_attempts - 1:
                        sleep_time = delay_seconds * (backoff_factor ** attempt)
                        logging.info(f"Retrying in {sleep_time:.1f} seconds...")
                        time.sleep(sleep_time)
                    else:
                        logging.error(f"Max retries reached for API call due to unexpected error. Giving up.")
                        raise
        return wrapper
    return decorator

# --- Meraki API Initialization ---
dashboard = None # Initialize as None
try:
    if not MERAKI_API_KEY:
        raise ValueError("MERAKI_API_KEY environment variable is not set. Please set it securely.")
    if not MERAKI_ORG_ID:
        raise ValueError("MERAKI_ORG_ID environment variable is not set. Please set it securely.")

    dashboard = meraki.DashboardAPI(MERAKI_API_KEY, suppress_logging=True)
    logging.info("Meraki Dashboard API session initialized.")
except ValueError as ve:
    logging.error(f"Configuration Error: {ve}")
    exit(1)
except Exception as e:
    logging.error(f"Failed to initialize Meraki Dashboard API. Details: {e}")
    exit(1) # Exit if API initialization fails

# --- Data Fetching Function ---
@retry(max_attempts=5, delay_seconds=10) # Apply retry logic
def fetch_switch_energy_data(organization_id, t0=None, t1=None, timespan=None):
    """
    Fetches energy usage for top switches in an organization over a given time range.
    The Meraki API returns data in Joules.
    """
    logging.info(f"Fetching energy data for organization {organization_id}...")
    # Prioritize t0/t1, then timespan
    if t0 and t1:
        energy_data = dashboard.organizations.getOrganizationSummaryTopSwitchesByEnergyUsage(
            organization_id,
            t0=t0,
            t1=t1
        )
    elif timespan:
        energy_data = dashboard.organizations.getOrganizationSummaryTopSwitchesByEnergyUsage(
            organization_id,
            timespan=timespan
        )
    else:
        raise ValueError("Either 't0' and 't1' or 'timespan' must be provided for energy data fetching.")
    
    return energy_data

# --- Data Processing Function ---
def process_energy_data(energy_data, current_timestamp, interval_duration_seconds):
    """
    Processes raw energy data from Meraki API into a list of structured log entries.
    """
    processed_entries = []
    if energy_data:
        for switch in energy_data:
            switch_mac = switch.get('mac', 'N/A')
            switch_name = switch.get('name', 'N/A')
            switch_model = switch.get('model', 'N/A')
            # Use .get('total', 0) to default to 0 if 'total' is missing or null
            total_joules = switch.get('usage', {}).get('total', 0) 

            # Ensure total_joules is treated as a number
            if not isinstance(total_joules, (int, float)):
                logging.warning(f"Non-numeric total_joules ({total_joules}) for switch {switch_name}. Defaulting to 0.")
                total_joules = 0

            # Convert Joules to kWh (1 kWh = 3.6 * 10^6 Joules)
            total_kwh = total_joules / 3_600_000

            log_entry = {
                "timestamp": current_timestamp,
                "switch_name": switch_name,
                "switch_mac": switch_mac,
                "switch_model": switch_model,
                "total_energy_kwh_interval": round(total_kwh, 6), # Round for cleaner output
                "timespan_seconds": interval_duration_seconds
            }
            processed_entries.append(log_entry)
            logging.info(f"Processed: {current_timestamp} | Switch: {switch_name} ({switch_mac}) | Model: {switch_model} | Energy (last {interval_duration_seconds/60:.0f}min): {total_kwh:.6f} kWh")
    else:
        logging.info("No energy data retrieved from Meraki API for this interval.")
    return processed_entries

# --- Data Saving Function (CSV) ---
def save_to_csv(data_entries, csv_file_object):
    """
    Saves a list of data entries to the CSV file.
    Assumes csv_file_object is an open file object with a csv.writer.
    """
    if not data_entries:
        return

    writer = csv.writer(csv_file_object)
    # Write headers only if the file is new (handled by initialize_csv)
    # For subsequent writes, just write rows
    for entry in data_entries:
        writer.writerow(entry.values())
    csv_file_object.flush() # Ensure data is written to disk immediately

# --- Main Logging Loop ---
def main_meraki_logger(backfill_days=0):
    """
    Main loop to continuously fetch and log Meraki switch energy data.
    Can also perform a historical backfill.
    """
    # Open CSV file once for the duration of the script run
    csv_file = None
    try:
        is_new_file = not os.path.exists(OUTPUT_CSV_FILENAME)
        csv_file = open(OUTPUT_CSV_FILENAME, 'a', newline='')
        if is_new_file:
            headers = [
                "timestamp",
                "switch_name",
                "switch_mac",
                "switch_model",
                "total_energy_kwh_interval",
                "timespan_seconds"
            ]
            csv.writer(csv_file).writerow(headers)
            logging.info(f"Created new log file: {OUTPUT_CSV_FILENAME} with headers.")
        else:
            logging.info(f"Appending to existing log file: {OUTPUT_CSV_FILENAME}.")

        logging.info(f"\nStarting Meraki switch energy logging. Data will be saved to {OUTPUT_CSV_FILENAME}")
        logging.info(f"Logging interval: {LOG_INTERVAL_MINUTES} minutes.")

        # --- Historical Backfill ---
        if backfill_days > 0:
            logging.info(f"Initiating historical backfill for {backfill_days} days...")
            end_backfill = datetime.now()
            for i in range(backfill_days):
                t1 = end_backfill - timedelta(days=i)
                t0 = t1 - timedelta(minutes=LOG_INTERVAL_MINUTES) # Fetch data for one interval
                
                logging.info(f"Backfilling data for interval: {t0.isoformat()} to {t1.isoformat()}")
                try:
                    energy_data = fetch_switch_energy_data(MERAKI_ORG_ID, t0=t0.isoformat(), t1=t1.isoformat())
                    processed_entries = process_energy_data(energy_data, t1.isoformat(), LOG_INTERVAL_MINUTES * 60)
                    save_to_csv(processed_entries, csv_file)
                    # --- YOUR ACTION: Push Backfilled Data to PostgreSQL Database (UNCOMMENT AND IMPLEMENT) ---
                    # Similar to the real-time logging, but for historical data
                    # for entry in processed_entries:
                    #     your_db_connector.insert_backfill_data(entry)
                except Exception as e:
                    logging.error(f"Error during backfill for {t0.isoformat()} to {t1.isoformat()}: {e}")
                time.sleep(1) # Small delay to respect API rate limits during backfill
            logging.info("Historical backfill completed.")

        # --- Real-time Logging Loop ---
        while True:
            try:
                current_timestamp = datetime.now().isoformat()
                timespan_seconds = LOG_INTERVAL_MINUTES * 60

                energy_data = fetch_switch_energy_data(MERAKI_ORG_ID, timespan=timespan_seconds)
                processed_entries = process_energy_data(energy_data, current_timestamp, timespan_seconds)
                save_to_csv(processed_entries, csv_file)

                # --- YOUR ACTION: Push Real-time Data to PostgreSQL Database (UNCOMMENT AND IMPLEMENT) ---
                # This is where you would integrate with your PostgreSQL database.
                # Example (conceptual):
                # for entry in processed_entries:
                #     try:
                #         db_connection = your_db_connector.connect()
                #         cursor = db_connection.cursor()
                #         insert_query = """
                #         INSERT INTO meraki_energy_logs (timestamp, switch_name, switch_mac, switch_model, energy_kwh, interval_seconds)
                #         VALUES (%s, %s, %s, %s, %s, %s);
                #         """
                #         cursor.execute(insert_query, (entry['timestamp'], entry['switch_name'], entry['switch_mac'], entry['switch_model'], entry['total_energy_kwh_interval'], entry['timespan_seconds']))
                #         db_connection.commit()
                #         cursor.close()
                #         db_connection.close()
                #         logging.info(f"Data for {entry['switch_name']} pushed to DB.")
                #     except Exception as db_e:
                #         logging.error(f"Failed to push data to database for {entry['switch_name']}. Details: {db_e}")

            except KeyboardInterrupt:
                logging.info("\nLogging stopped by user.")
                break # Exit the loop on Ctrl+C
            except Exception as e:
                logging.error(f"An unexpected error occurred in the main logging loop: {e}")

            # Wait for the next logging interval
            logging.info(f"Waiting {LOG_INTERVAL_MINUTES} minutes for next log cycle...")
            time.sleep(LOG_INTERVAL_MINUTES * 60)

    finally:
        if csv_file:
            csv_file.close()
            logging.info(f"CSV file '{OUTPUT_CSV_FILENAME}' closed.")

# --- Script Entry Point ---
if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Meraki Switch Energy Data Collector. Logs total energy consumption (including PoE)."
    )
    parser.add_argument(
        '--backfill-days',
        type=int,
        default=0,
        help='Number of past days to backfill historical data. Data is fetched in LOG_INTERVAL_MINUTES chunks.'
    )
    args = parser.parse_args()

    # The check for MERAKI_API_KEY and MERAKI_ORG_ID is now done after load_dotenv()
    # and before Meraki DashboardAPI initialization.
    if not MERAKI_API_KEY or not MERAKI_ORG_ID:
        logging.error("MERAKI_API_KEY and MERAKI_ORG_ID must be set as environment variables in a .env file.")
        logging.error("Please ensure you have created a .env file in the script's directory with these variables.")
        exit(1) # Exit if essential environment variables are missing

    main_meraki_logger(backfill_days=args.backfill_days)
