use crate::can::{Frame, QUEUE_LIMIT};
use anyhow::{Context, Result, ensure};
use serde::Deserialize;
use std::{
    collections::{HashMap, VecDeque},
    fs::File,
    io::{BufRead, BufReader, Read},
    path::Path,
};

fn switches(value: u32) -> Result<u32> {
    ensure!(
        value & !0x01fffffe == 0,
        "switch inputs must fit bits 1..24"
    );
    Ok(value)
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Reply {
    request: Frame,
    response: Frame,
}

fn replies(records: Vec<Reply>) -> Result<HashMap<Frame, Frame>> {
    let mut result = HashMap::new();
    for Reply {
        mut request,
        mut response,
    } in records
    {
        request.normalize()?;
        response.normalize()?;
        ensure!(
            result.insert(request, response).is_none(),
            "duplicate CAN request"
        );
    }
    Ok(result)
}

#[derive(Deserialize)]
#[serde(tag = "kind")]
enum Record {
    #[serde(rename = "can")]
    Can {
        step: u64,
        period_steps: Option<u64>,
        until_step: Option<u64>,
        unit: usize,
        id: u32,
        #[serde(default)]
        extended: bool,
        data: String,
    },
    #[serde(rename = "can-reply")]
    CanReply(Reply),
}

struct Scheduled {
    step: u64,
    repeat: Option<(u64, u64)>,
    frame: Frame,
}

#[derive(Default)]
pub struct VehicleProfile {
    events: VecDeque<Scheduled>,
    pub replies: HashMap<Frame, Frame>,
}

impl VehicleProfile {
    pub fn load(path: &Path) -> Result<Self> {
        let mut file = BufReader::new(File::open(path)?);
        let mut events = Vec::new();
        let mut records = Vec::new();
        let mut line = String::new();
        for number in 1..=QUEUE_LIMIT + 1 {
            line.clear();
            if (&mut file).take(16385).read_line(&mut line)? == 0 {
                break;
            }
            ensure!(
                line.len() <= 16384,
                "vehicle profile line {number} exceeds 16 KiB"
            );
            ensure!(number <= QUEUE_LIMIT, "too many vehicle profile records");
            match serde_json::from_str(&line)
                .with_context(|| format!("vehicle profile line {number}"))?
            {
                Record::Can {
                    step,
                    period_steps,
                    until_step,
                    unit,
                    id,
                    extended,
                    data,
                } => {
                    let repeat = if let Some(period) = period_steps {
                        let end = until_step.context("periodic CAN event requires until_step")?;
                        ensure!(
                            period >= 1024 && end >= step,
                            "invalid periodic CAN event bounds"
                        );
                        Some((period, end))
                    } else {
                        None
                    };
                    let mut frame = Frame {
                        unit,
                        id,
                        extended,
                        data,
                    };
                    frame.normalize()?;
                    events.push(Scheduled {
                        step,
                        repeat,
                        frame,
                    });
                }
                Record::CanReply(record) => records.push(record),
            }
        }
        events.sort_by_key(|event| event.step);
        Ok(Self {
            events: events.into(),
            replies: replies(records)?,
        })
    }

    pub fn poll(&mut self, now: u64, pending: &mut VecDeque<Frame>) {
        while pending.len() < QUEUE_LIMIT
            && self.events.front().is_some_and(|event| event.step <= now)
        {
            let mut event = self.events.pop_front().unwrap();
            pending.push_back(event.frame.clone());
            if let Some((period, end)) = event.repeat
                && let Some(next) = event.step.checked_add(period).filter(|&step| step <= end)
            {
                event.step = next;
                let index = self.events.partition_point(|other| other.step <= next);
                self.events.insert(index, event);
            }
        }
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct State {
    switches: Option<u32>,
    #[serde(default)]
    can: Vec<Frame>,
    replies: Option<Vec<Reply>>,
}

pub struct VehicleState {
    pub switches: Option<u32>,
    pub frames: Vec<Frame>,
    pub replies: Option<HashMap<Frame, Frame>>,
}

impl VehicleState {
    pub fn parse(data: &[u8], queued: usize) -> Result<Self> {
        ensure!(data.len() <= 16384, "vehicle state exceeds 16 KiB");
        let mut state: State = serde_json::from_slice(data)?;
        ensure!(
            queued + state.can.len() <= QUEUE_LIMIT,
            "CAN input queue full"
        );
        for frame in &mut state.can {
            frame.normalize()?;
        }
        Ok(Self {
            switches: state.switches.map(switches).transpose()?,
            frames: state.can,
            replies: state.replies.map(replies).transpose()?,
        })
    }
}
