<?php
/**
 * Pre-generated topic summaries for interest popups. The popup only ever
 * reads cache (term meta); generation happens in the queue ahead of time.
 * Nothing calls Pollen on a page view, ever.
 */

if ( ! defined( 'ABSPATH' ) ) {
	exit;
}

class Pollen_Summaries {

	const META_SUMMARY   = 'pollen_summary';
	const META_SOURCES   = 'pollen_sources';      // JSON [{title, url, authority}]
	const META_GENERATED = 'pollen_generated_at'; // unix timestamp
	const META_STATUS    = 'pollen_status';       // fresh | queued | failed

	public static function taxonomy() {
		return defined( 'POLLEN_INTEREST_TAXONOMY' ) ? POLLEN_INTEREST_TAXONOMY : 'interest';
	}

	public static function ttl_seconds() {
		$days = defined( 'POLLEN_SUMMARY_TTL_DAYS' ) ? max( 1, (int) POLLEN_SUMMARY_TTL_DAYS ) : 30;
		return $days * DAY_IN_SECONDS;
	}

	public static function prompt_for( $term_name ) {
		return 'Give a short factual overview of the topic "' . $term_name . '" in 3-4 sentences, for someone seeing it on a profile.';
	}

	/**
	 * The 5-minute scan: terms with no summary, a failed one, or one older
	 * than the TTL get queued. Capped per scan so a big site warms up over
	 * hours instead of flooding the queue.
	 */
	public static function scan_and_enqueue() {
		$terms = get_terms( array(
			'taxonomy'   => self::taxonomy(),
			'hide_empty' => false,
			'number'     => 200,
			'fields'     => 'all',
		) );
		if ( is_wp_error( $terms ) ) {
			return;
		}
		$queued = 0;
		foreach ( $terms as $term ) {
			if ( $queued >= 25 ) {
				break; // scan cap: the worker only does ~1/min anyway
			}
			$status    = get_term_meta( $term->term_id, self::META_STATUS, true );
			$generated = (int) get_term_meta( $term->term_id, self::META_GENERATED, true );
			$stale     = $generated && ( time() - $generated ) > self::ttl_seconds();
			$missing   = '' === get_term_meta( $term->term_id, self::META_SUMMARY, true );
			if ( 'queued' === $status ) {
				continue;
			}
			if ( $missing || $stale ) {
				self::enqueue_term( $term->term_id, $term->name );
				$queued++;
			}
		}
	}

	public static function enqueue_term( $term_id, $term_name = null ) {
		if ( null === $term_name ) {
			$term = get_term( $term_id );
			if ( ! $term || is_wp_error( $term ) ) {
				return;
			}
			$term_name = $term->name;
		}
		update_term_meta( $term_id, self::META_STATUS, 'queued' );
		Pollen_Queue::enqueue( 'summary', $term_id, self::prompt_for( $term_name ) );
	}

	/** Called by the worker on success. */
	public static function store_result( $term_id, $text, $sources ) {
		// wp_slash: the meta API unslashes values, which strips the escape
		// backslashes out of JSON (quotes and \uXXXX in source titles) and
		// out of the text itself.
		update_term_meta( $term_id, self::META_SUMMARY, wp_slash( wp_kses_post( $text ) ) );
		update_term_meta( $term_id, self::META_SOURCES, wp_slash( wp_json_encode( array_slice( $sources, 0, 10 ) ) ) );
		update_term_meta( $term_id, self::META_GENERATED, time() );
		update_term_meta( $term_id, self::META_STATUS, 'fresh' );
	}

	/** Called by the worker when an item exhausts its retries. */
	public static function mark_failed( $term_id ) {
		update_term_meta( $term_id, self::META_STATUS, 'failed' );
	}

	/**
	 * GET /wp-json/pollen/v1/summary?term_id=N
	 * Cache only. A miss enqueues the term and answers status "pending".
	 */
	public static function rest_get_summary( $request ) {
		$term_id = (int) $request['term_id'];
		$term    = get_term( $term_id, self::taxonomy() );
		if ( ! $term || is_wp_error( $term ) ) {
			return new WP_Error( 'pollen_no_term', 'unknown interest', array( 'status' => 404 ) );
		}
		$summary = get_term_meta( $term_id, self::META_SUMMARY, true );
		if ( '' === $summary ) {
			self::enqueue_term( $term_id, $term->name );
			return rest_ensure_response( array(
				'status'  => 'pending',
				'term'    => $term->name,
				'message' => 'summary coming soon',
			) );
		}
		$sources = json_decode( get_term_meta( $term_id, self::META_SOURCES, true ), true );
		return rest_ensure_response( array(
			'status'       => 'ready',
			'term'         => $term->name,
			'summary'      => $summary,
			'sources'      => is_array( $sources ) ? $sources : array(),
			'generated_at' => (int) get_term_meta( $term_id, self::META_GENERATED, true ),
		) );
	}
}

/** Editing or creating an interest invalidates its summary. */
add_action( 'edited_term', function ( $term_id, $tt_id, $taxonomy ) {
	if ( $taxonomy === Pollen_Summaries::taxonomy() ) {
		Pollen_Summaries::enqueue_term( $term_id );
	}
}, 10, 3 );
add_action( 'created_term', function ( $term_id, $tt_id, $taxonomy ) {
	if ( $taxonomy === Pollen_Summaries::taxonomy() ) {
		Pollen_Summaries::enqueue_term( $term_id );
	}
}, 10, 3 );
