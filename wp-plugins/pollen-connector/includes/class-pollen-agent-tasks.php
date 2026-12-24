<?php
/**
 * Agent mode: "cron without the syntax". A task is a plain-language
 * description plus a plain-language schedule. The schedule is parsed ONCE
 * at save time; the 5-minute tick only compares timestamps. Due tasks go
 * into the SAME queue as the summaries, so one worker owns the rate budget.
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

class Pollen_Agent_Tasks {

	const CPT          = 'pollen_agent_task';
	const RESULT_CPT   = 'pollen_agent_result';
	const DEFAULT_HOUR = 8; // fallback: daily at 8, site time

	public static function register() {
		register_post_type( self::CPT, array(
			'label'    => 'Agent Tasks',
			'public'   => false,
			'show_ui'  => true,
			'supports' => array( 'title', 'author' ),
			'menu_icon' => 'dashicons-clock',
		) );
		register_post_type( self::RESULT_CPT, array(
			'label'   => 'Agent Results',
			'public'  => false,
			'show_ui' => true,
			'supports' => array( 'title', 'editor', 'author' ),
		) );
	}

	/**
	 * Parse a plain-language schedule phrase. Returns array with keys
	 * type (daily|weekdays|weekly), weekday (0 Sun - 6 Sat, weekly only),
	 * hour, minute, parsed (bool; false means the daily fallback was used).
	 * Runs once, at save time.
	 */
	public static function parse_schedule( $phrase ) {
		$p = strtolower( trim( (string) $phrase ) );
		$out = array( 'type' => 'daily', 'weekday' => null, 'hour' => self::DEFAULT_HOUR, 'minute' => 0, 'parsed' => false );
		if ( '' === $p ) {
			return $out;
		}
		// Time of day: "at 9", "at 9:30", "at 9pm", "at 17:00"; "morning"
		// means 8, "noon" 12, "evening" 18, "night" 21.
		$hour = null; $minute = 0;
		if ( preg_match( '/\bat\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?\b/', $p, $m ) ) {
			$hour   = (int) $m[1];
			$minute = isset( $m[2] ) && '' !== $m[2] ? (int) $m[2] : 0;
			if ( isset( $m[3] ) && 'pm' === $m[3] && $hour < 12 ) {
				$hour += 12;
			}
			if ( isset( $m[3] ) && 'am' === $m[3] && 12 === $hour ) {
				$hour = 0;
			}
		} elseif ( false !== strpos( $p, 'morning' ) ) {
			$hour = 8;
		} elseif ( false !== strpos( $p, 'noon' ) ) {
			$hour = 12;
		} elseif ( false !== strpos( $p, 'evening' ) ) {
			$hour = 18;
		} elseif ( false !== strpos( $p, 'night' ) ) {
			$hour = 21;
		}
		if ( null !== $hour && ( $hour < 0 || $hour > 23 || $minute < 0 || $minute > 59 ) ) {
			$hour = null; // nonsense time -> fallback
		}

		// Day pattern.
		$days = array( 'sunday' => 0, 'monday' => 1, 'tuesday' => 2, 'wednesday' => 3, 'thursday' => 4, 'friday' => 5, 'saturday' => 6 );
		$weekday = null;
		foreach ( $days as $name => $num ) {
			if ( preg_match( '/\b' . $name . 's?\b/', $p ) ) {
				$weekday = $num;
				break;
			}
		}
		if ( preg_match( '/\bweekdays?\b|\bevery week ?day\b/', $p ) ) {
			$out['type']   = 'weekdays';
			$out['parsed'] = true;
		} elseif ( null !== $weekday ) {
			$out['type']    = 'weekly';
			$out['weekday'] = $weekday;
			$out['parsed']  = true;
		} elseif ( preg_match( '/\bdaily\b|\bevery (day|morning|evening|night)\b|\beach day\b/', $p ) ) {
			$out['type']   = 'daily';
			$out['parsed'] = true;
		}
		if ( null !== $hour ) {
			$out['hour']   = $hour;
			$out['minute'] = $minute;
			// A bare time ("at 9") is a valid daily schedule.
			$out['parsed'] = true;
		}
		return $out;
	}

	/** Next run strictly after $after (unix, UTC), honoring the site timezone. */
	public static function next_run( $schedule, $after ) {
		$tz  = wp_timezone();
		$now = new DateTime( '@' . $after );
		$now->setTimezone( $tz );
		$candidate = clone $now;
		$candidate->setTime( (int) $schedule['hour'], (int) $schedule['minute'], 0 );
		for ( $i = 0; $i < 8; $i++ ) {
			$dow = (int) $candidate->format( 'w' );
			$due =
				( 'daily' === $schedule['type'] ) ||
				( 'weekdays' === $schedule['type'] && $dow >= 1 && $dow <= 5 ) ||
				( 'weekly' === $schedule['type'] && $dow === (int) $schedule['weekday'] );
			if ( $due && $candidate->getTimestamp() > $after ) {
				return $candidate->getTimestamp();
			}
			$candidate->modify( '+1 day' );
			$candidate->setTime( (int) $schedule['hour'], (int) $schedule['minute'], 0 );
		}
		return $after + DAY_IN_SECONDS; // unreachable, but never loop forever
	}

	/** Save hook: parse the phrase once and store the plan. */
	public static function on_save( $post_id, $post ) {
		if ( $post->post_type !== self::CPT || 'auto-draft' === $post->post_status ) {
			return;
		}
		$phrase   = get_post_meta( $post_id, 'schedule_phrase', true );
		$schedule = self::parse_schedule( $phrase );
		update_post_meta( $post_id, 'schedule_parsed', wp_slash( wp_json_encode( $schedule ) ) );
		update_post_meta( $post_id, 'schedule_fallback_used', $schedule['parsed'] ? '0' : '1' );
		update_post_meta( $post_id, 'next_run_at', self::next_run( $schedule, time() ) );
	}

	/** The 5-minute tick: timestamps only, no parsing. */
	public static function enqueue_due_tasks() {
		$tasks = get_posts( array(
			'post_type'      => self::CPT,
			'post_status'    => 'publish',
			'posts_per_page' => 50,
			'meta_query'     => array(
				array( 'key' => 'next_run_at', 'value' => time(), 'compare' => '<=', 'type' => 'NUMERIC' ),
				array( 'key' => 'enabled', 'value' => '1' ),
			),
		) );
		foreach ( $tasks as $task ) {
			$description = get_post_meta( $task->ID, 'task_description', true );
			if ( '' === $description ) {
				$description = $task->post_title;
			}
			// Topic first, instruction last: a leading instruction gets
			// echoed back as the answer's opening words (seen on staging).
			$prompt = $description . ' - give a concise, current update.';
			Pollen_Queue::enqueue( 'agent_task', $task->ID, $prompt );
			$schedule = json_decode( get_post_meta( $task->ID, 'schedule_parsed', true ), true );
			if ( ! is_array( $schedule ) ) {
				$schedule = self::parse_schedule( '' );
			}
			update_post_meta( $task->ID, 'next_run_at', self::next_run( $schedule, time() ) );
			update_post_meta( $task->ID, 'last_run_at', time() );
		}
	}

	/** Called by the worker on success: a dated result under the task. */
	public static function store_result( $task_id, $text, $sources ) {
		$task = get_post( $task_id );
		if ( ! $task ) {
			return;
		}
		$result_id = wp_insert_post( array(
			'post_type'    => self::RESULT_CPT,
			'post_status'  => 'publish',
			'post_author'  => $task->post_author,
			'post_parent'  => $task_id,
			'post_title'   => $task->post_title . ' - ' . wp_date( 'Y-m-d H:i' ),
			// wp_slash: wp_insert_post and the meta API unslash their input,
			// which would strip backslashes out of the text and break the
			// sources JSON (quotes and \uXXXX in titles).
			'post_content' => wp_slash( wp_kses_post( $text ) ),
		) );
		if ( $result_id && ! is_wp_error( $result_id ) ) {
			update_post_meta( $result_id, 'pollen_sources', wp_slash( wp_json_encode( array_slice( $sources, 0, 10 ) ) ) );
		}
		if ( 'email' === get_post_meta( $task_id, 'delivery', true ) ) {
			$user = get_userdata( $task->post_author );
			if ( $user && $user->user_email ) {
				wp_mail( $user->user_email, 'Your briefing: ' . $task->post_title, wp_strip_all_tags( $text ) );
			}
		}
	}
}

add_action( 'init', array( 'Pollen_Agent_Tasks', 'register' ) );
add_action( 'save_post', array( 'Pollen_Agent_Tasks', 'on_save' ), 10, 2 );
