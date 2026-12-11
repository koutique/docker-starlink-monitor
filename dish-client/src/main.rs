// Adapted from bigmalloy/starlink-panel. See dish-client/LICENSE for the upstream license.
#![recursion_limit = "256"]

use clap::{Parser, ValueEnum};
use serde_json::{json, Value};
use starlink_grpc_client::client::DishClient;
use starlink_grpc_client::space_x::api::device::{
    device_client::DeviceClient, request, response, RebootRequest, Request,
};
use std::error::Error;
use std::time::Duration;

#[derive(Clone, ValueEnum)]
enum Command {
    Dish,
    Reboot,
}

#[derive(Parser)]
struct Args {
    command: Command,

    #[arg(short = 'd', long = "dish", default_value = "http://192.168.100.1:9200")]
    address: String,
}

type Result<T> = std::result::Result<T, Box<dyn Error>>;

fn main() -> Result<()> {
    let args = Args::parse();
    let runtime = tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()?;
    let result = runtime.block_on(async {
        tokio::time::timeout(Duration::from_secs(8), async {
            match args.command {
                Command::Dish => dish_status(&args.address).await,
                Command::Reboot => reboot_dish(&args.address).await,
            }
        }).await
    });
    let output = match result {
        Ok(Ok(value)) => value,
        Ok(Err(error)) => json!({"error": error.to_string()}),
        Err(_) => json!({"error": "The dish did not respond within 8 seconds."}),
    };
    println!("{output}");
    Ok(())
}

async fn dish_status(address: &str) -> Result<Value> {
    let mut client = DishClient::connect(address).await?;
    let status = client.get_status().await?;
    let Some(response::Response::DishGetStatus(dish)) = status.raw.response.as_ref() else {
        return Err("The API returned no dish status.".into());
    };

    let info = dish.device_info.as_ref();
    let obstruction = dish.obstruction_stats.as_ref();
    let alignment = dish.alignment_stats.as_ref();
    let alerts = dish.alerts.as_ref();
    let gps = dish.gps_stats.as_ref();

    let rf_ready = dish.ready_states.as_ref().is_some_and(|ready| ready.rf);
    let latency_reported = dish.pop_ping_latency_ms.is_finite() && dish.pop_ping_latency_ms > 0.0;
    // Some Gen 3 firmware reports an unknown disablement code while online.
    let disablement = match dish.disablement_code {
        0 => "OKAY",
        1 if rf_ready || latency_reported => "OKAY",
        1 => "UNKNOWN_REASON",
        2 => "AWAITING_PAYMENT",
        3 => "HARDWARE_NOT_ACTIVATED",
        4 => "HARDWARE_CHANGE_SUSPENDED",
        5 => "ACCOUNT_DISABLED",
        _ => "UNKNOWN_REASON",
    };
    let state = match disablement {
        "OKAY" if rf_ready || latency_reported => "CONNECTED",
        "OKAY" => "SEARCHING",
        "UNKNOWN_REASON" => "UNKNOWN",
        _ => "DISABLED",
    };

    Ok(json!({
        "available": true,
        "state": state,
        "uptime": dish.device_state.as_ref().map(|state| state.uptime_s),
        "hardware": info.map(|info| &info.hardware_version),
        "software": info.map(|info| &info.software_version),
        "dish_id": info.map(|info| &info.id),
        "latency_ms": latency_reported.then_some(dish.pop_ping_latency_ms),
        "drop_rate": dish.pop_ping_drop_rate,
        "fraction_obstructed": obstruction.map(|stats| stats.fraction_obstructed),
        "currently_obstructed": obstruction.map(|stats| stats.currently_obstructed),
        "downlink_bps": dish.downlink_throughput_bps,
        "uplink_bps": dish.uplink_throughput_bps,
        "snr_above_noise": dish.is_snr_above_noise_floor,
        "eth_speed_mbps": (dish.eth_speed_mbps > 0).then_some(dish.eth_speed_mbps),
        "gps_sats": gps.map(|stats| stats.gps_sats),
        "gps_valid": gps.map(|stats| stats.gps_valid),
        "elevation_deg": dish.boresight_elevation_deg,
        "alignment": alignment.map(|stats| json!({
            "attitude": stats.attitude_estimation_state().as_str_name(),
            "tilt": stats.tilt_angle_deg,
            "elevation": stats.boresight_elevation_deg,
            "target_elevation": stats.desired_boresight_elevation_deg,
            "azimuth": stats.boresight_azimuth_deg,
            "target_azimuth": stats.desired_boresight_azimuth_deg,
        })),
        "alerts": alerts.map(|alerts| json!({
            "heating": alerts.is_heating,
            "throttle": alerts.thermal_throttle,
            "shutdown": alerts.thermal_shutdown,
            "psu_throttle": alerts.power_supply_thermal_throttle,
            "motors": alerts.motors_stuck,
            "mast": alerts.mast_not_near_vertical,
            "slow_ethernet": alerts.slow_ethernet_speeds,
            "roaming": alerts.roaming,
        })),
        "disablement": disablement,
        "software_update": dish.software_update_state().as_str_name(),
        "snow_melt": dish.config.as_ref().map(|config| config.snow_melt_mode().as_str_name()),
    }))
}

async fn reboot_dish(address: &str) -> Result<Value> {
    let mut client = DeviceClient::connect(address.to_owned()).await?;
    let response = client.handle(Request {
        request: Some(request::Request::Reboot(RebootRequest {})),
        ..Default::default()
    }).await?.into_inner();

    if matches!(response.response, Some(response::Response::Reboot(_))) {
        Ok(json!({"success": true}))
    } else {
        Err("The dish did not acknowledge the reboot.".into())
    }
}
